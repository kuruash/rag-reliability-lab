# Single-host HTTPS deployment

Use Docker Compose v2.24.4 or newer with both compose files. The deployment overlay removes all four datastore port mappings. API and frontend bind to loopback. The process-local metrics and dependency readiness routes are available to operators on the host.

## First install

Store the filled template outside the checkout with mode 0600. Configure a unique production database and a dedicated deployment host. The base infrastructure volume names and network are explicit; changing only the Compose project name does not isolate them from development.

```bash
umask 077
export RAG_DEPLOY_ENV="$HOME/.config/rag-lab/production.env"
mkdir -p "$(dirname "$RAG_DEPLOY_ENV")"
# First install only. Preserve any existing configuration.
if [ ! -e "$RAG_DEPLOY_ENV" ]; then install -m 600 deploy/.env.production.example "$RAG_DEPLOY_ENV"; fi
"${EDITOR:-vi}" "$RAG_DEPLOY_ENV"
dc() { docker compose --env-file "$RAG_DEPLOY_ENV" -f compose.yaml -f compose.deploy.yaml "$@"; }
dc config --quiet
dc build
dc up -d --wait postgres redis minio qdrant
dc run --rm migrate
```

Use the bootstrap login and its database at host `postgres` in the migration URL. Put a separate login, `rag_runtime`, in the runtime URL. URL-encode password components. After migration, open an operator session:

```bash
dc exec postgres sh -c 'exec psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"'
```

For a fresh database run the following as the migration owner. Set the runtime password at the interactive prompt. The default privileges apply to future tables created by this same owner.

```sql
CREATE ROLE rag_runtime LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE;
\password rag_runtime
GRANT USAGE ON SCHEMA public TO rag_runtime;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO rag_runtime;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO rag_runtime;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO rag_runtime;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO rag_runtime;
```

Provision bucket `rag-lab-documents` before starting the API. Using a private MinIO administrative client, create an application user, create a policy from `deploy/bucket-policy.json`, and attach only that policy to the user. Set its access and secret keys in the S3 variables. Reserve MinIO root credentials for bootstrap and recovery. API and worker share the bucket identity; dispatcher only needs database and Redis access. Set a spending-limited LLM key for API Chat. The legacy runtime S3 setting names include ROOT but receive the scoped keys.

```bash
dc up -d --wait api dispatcher worker frontend
curl -fsS http://127.0.0.1:8000/health/ready
dc exec -T api python -c 'from rag_lab.embeddings import create_embedding_provider; assert len(create_embedding_provider().embed(["probe"])[0]) == 384'
dc exec -T -e HF_HUB_OFFLINE=1 worker python -c 'from rag_lab.embeddings import create_embedding_provider; assert len(create_embedding_provider().embed(["probe"])[0]) == 384'
```

The first probe downloads the pinned CPU model into the project model_cache volume. The second reads that same cache offline. Allow outbound HTTPS on first use or pre-seed the pinned Hugging Face repository using a trusted offline copy. The cache is reproducible and may be omitted from backups.

To bootstrap scoped object-store access with MinIO Client, use a private admin alias on the host or inside the MinIO container. From a trusted admin session with the policy file available:

```bash
mc mb --ignore-existing admin/rag-lab-documents
mc admin policy create admin rag-documents deploy/bucket-policy.json
mc admin user add admin "$APP_ACCESS_KEY" "$APP_SECRET_KEY"
mc admin policy attach admin rag-documents --user "$APP_ACCESS_KEY"
```

Use a private terminal and disable shell tracing for credential provisioning. Protect the MinIO Client configuration and clear transient credential variables afterward.

## Public edge

Install `deploy/Caddyfile` in host Caddy, set RAG_PUBLIC_HOST in the service environment to the public hostname, validate the configuration and reload after DNS approval. Allow inbound TCP 80/443 for certificate issuance and HTTPS, and restrict SSH to operators. Deny other inbound ports on IPv4 and IPv6. The proxy forwards /api/v1/* to the authenticated backend and serves the SPA from nginx. Health, metrics and documentation paths return 404 externally. Verify this from outside the host.

Set VITE_API_BASE_URL, VITE_AUTH0_REDIRECT_URI and RAG_LAB_CORS_ALLOWED_ORIGINS to the exact public HTTPS origin. Register that same URL in the Auth0 SPA's Allowed Callback URLs, Allowed Logout URLs and Allowed Web Origins. Match the API audience and issuer, including the issuer trailing slash, and use the issuer's HTTPS JWKS. Rebuild frontend after changing public Vite values. Provision verified tenant membership using the README operator CLI. Verify Chrome login, refresh, protected access and logout on the real origin.

## Consistent cold backup and restore

Schedule downtime. Disable ingress and operator writes, allow in-progress jobs to finish, stop api, dispatcher and worker, then cleanly stop postgres, minio, qdrant and redis. Confirm all are exited with `dc ps -a`. Record the exact image digests, database major version, migration revision and container-to-volume mappings. Take an encrypted storage snapshot covering **all four named data volumes at this stopped checkpoint**, or use encrypted whole-volume backups with the services stopped throughout. PostgreSQL contains identity, lifecycle, outbox and job records; MinIO contains versioned source objects and IAM state; Qdrant contains the corresponding index; Redis contains streams, pending deliveries and AOF. Separate live copies at different times can disagree. Securely back up the environment file, TLS state and encryption keys separately from the data. Keep an off-host copy with restricted restore access. Resume the original stack and check readiness.

For example, in Bash with `set -euo pipefail` and `umask 077`, the following streams a single stopped volume directly to a recipient-encrypted archive. Use age with an operator-managed recipient. Repeat for all four volumes under the same stopped checkpoint. Use a new backup directory for every checkpoint.

```bash
docker volume inspect "$SOURCE_VOLUME" >/dev/null
test ! -e "$BACKUP_DIR/$SOURCE_VOLUME.tar.age"
docker run --rm --network none --mount "type=volume,src=$SOURCE_VOLUME,dst=/source,readonly" \
  postgres:17.6 tar -C /source -cpf - . |
  age -r "$AGE_RECIPIENT" -o "$BACKUP_DIR/$SOURCE_VOLUME.tar.age"
```

On the isolated restore host, select an unused destination volume name for each archive. Start services only after all four decryptions and extractions succeed.

```bash
if docker volume inspect "$DEST_VOLUME" >/dev/null 2>&1; then
  echo "Restore requires a new destination volume" >&2
  exit 1
fi
docker volume create "$DEST_VOLUME"
age -d -i "$AGE_IDENTITY" "$BACKUP_DIR/$SOURCE_VOLUME.tar.age" |
  docker run --rm -i --network none --mount "type=volume,src=$DEST_VOLUME,dst=/restore" \
    postgres:17.6 tar -C /restore -xpf -
```

Restore the entire checkpoint into **fresh empty volumes on an isolated host** using the recorded versions and original ownership and permissions. Explicitly set all four RAG_LAB_*_VOLUME names, isolate the network and keep ingress disabled. Restore credentials, start stores, and check PostgreSQL migration head, representative identity and job rows, S3 object checksums, Qdrant point counts, Redis streams and consumer groups. Start application services, confirm readiness, retrieval and grounded citations for a known document, and check pending jobs recover before admitting traffic. Never overlay a restore onto live volumes. Record recovery time and backup age before declaring a recovery objective.
