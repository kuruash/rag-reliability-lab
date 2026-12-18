# Local development scripts

These scripts start and stop the local Compose services, FastAPI API,
transactional-outbox dispatcher, Redis worker, and React frontend.

From the repository root:

```bash
make setup                 # first time only
chmod 600 .env             # first time, after configuring secrets
./scripts/start-local.sh
./scripts/status-local.sh
```

Open `http://localhost:5173` for the browser application. The API is at
`http://127.0.0.1:8000`.

To stop the application processes and Compose services while preserving named
volumes:

```bash
./scripts/stop-local.sh
```

The scripts write logs and PID files under `.runtime/`, which is ignored by
Git. They do not run `docker compose down -v` and therefore do not remove
database, Qdrant, MinIO, or Redis volumes.

Application stop operations validate the PID's command line before sending a
signal. Startup also refuses to create a duplicate API, dispatcher, worker, or
frontend process when a matching process is already running. Compose reads the
repository `.env` for database and service endpoints; the scripts do not embed
credentials or database passwords.
