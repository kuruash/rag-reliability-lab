# RAG Reliability Lab web application

This is the Phase 6 React + TypeScript frontend. It provides document workflows from Milestone 2 plus semantic search, grounded chat, and Auth0-backed UI authentication.

## Development

From `apps/web/`:

```bash
npm install
npm run dev
```

Copy `.env.example` to `.env.local` and fill in the public Auth0 application settings. `.env.local` is ignored and must never contain a client secret or token. The Auth0 API audience must be exactly the backend's `RAG_LAB_AUTH_AUDIENCE` value:

```bash
cp .env.example .env.local
npm run dev
```

For the configured dashboard, use `https://api.rag-reliability-lab.dev` as `VITE_AUTH0_AUDIENCE`. Register the local redirect URI (`http://localhost:5173`) and the deployed frontend redirect URI in Auth0. `VITE_API_BASE_URL` may be empty when the frontend is served from the API origin, or set to the FastAPI origin for local split development.

Checks:

```bash
npm run typecheck
npm test
npm run build
```

## API integration assumptions

The client mirrors the current FastAPI routes in `src/rag_lab/main.py`:

- `GET /health/live`
- `POST /api/v1/documents` with a PDF multipart field named `file`
- `GET /api/v1/documents?limit=50&cursor=...`
- `GET /api/v1/documents/{document_id}`
- `PUT /api/v1/documents/{document_id}` with a PDF multipart field named `file`
- `GET /api/v1/documents/{document_id}/versions`
- `DELETE /api/v1/documents/{document_id}`
- `GET /api/v1/jobs/{job_id}`
- `POST /api/v1/search`
- `POST /api/v1/chat`

The application requires an authenticated Auth0 session before rendering Documents, Search, or Chat. Auth0 is configured as a public SPA client using Authorization Code + PKCE, RS256 access tokens, and the custom RAG API audience. The SDK is configured with memory token caching and refresh tokens enabled; tokens are not written to localStorage. A page reload may require a new Auth0 redirect because the cache is intentionally memory-only.

Protected routes use the backend's shared authentication dependency. In production, the backend validates the Auth0 issuer, audience, RS256 signature, JWKS, and expiration before resolving `(issuer, subject)` to a local user and tenant. The frontend never sends a tenant identifier. In local development, set `VITE_AUTH_MODE=development` explicitly in a non-production Vite build to use the backend's fixed development principal; this mode is rejected from production behavior and is not an Auth0 fallback.

Authentication is an injectable `AccessTokenProvider` function. The Auth0 session adapter connects `getAccessTokenSilently({ authorizationParams: { audience } })` to that provider. Token-acquisition failures are converted to a safe user-facing error without exposing SDK details or token values. The API client does not automatically replay non-idempotent operations after a 401.

The UI distinguishes 401 (session missing or expired) from 403 (verified identity has no authorized application membership). Tenant membership remains a backend concern; this PR does not provision users or add login endpoints.

The backend returns HTTP 202 for upload and replacement because indexing is not assumed to be immediate. The Documents workflow displays the returned identifiers and polls job status. Search and chat responses are rendered only from the response contracts, including insufficient-evidence and abstained statuses.

Search sends `{ query, top_k? }` to `POST /api/v1/search` and renders the returned evidence text with its document ID, version, page, chunk, and actual relevance score. Empty results use the backend's optional `reason` without fabricating evidence.

Chat sends `{ question, top_k? }` to `POST /api/v1/chat`. Grounded answers render separately from citation metadata. Citation links identify the returned citation ID and document/version/page/chunk; the chat contract does not return source text, so the frontend does not invent or duplicate it. `insufficient_evidence` and `abstained` responses are shown as non-grounded outcomes. The special `evidence_changed_during_generation` reason is explained as an abstention and does not display citations.

Search and chat requests use an `AbortController`, cancel controls, and request sequence guards. A new submission aborts the previous request, unmounting aborts the active request, and late responses cannot replace a newer result. API errors are displayed as returned by the typed client without exposing access tokens.

Milestone 2 adds a Documents workflow that validates PDF MIME type, the `%PDF-` signature, and the backend's 10 MiB limit before upload. Upload and replacement use XMLHttpRequest when a progress callback is requested so the UI can show progress; the typed client retains its fetch path for callers that do not request progress. Ingestion status polls with one abortable loop, bounded exponential intervals, and terminal handling for `completed`, `failed`, and `canceled`. Unmounting aborts the current request and clears the pending timer.

The Documents page loads the authenticated tenant's visible documents from `GET /api/v1/documents`. The endpoint uses keyset pagination: send `limit` (1–100) and the opaque `cursor` returned as `next_cursor`; do not construct or interpret a cursor in the browser. The backend derives tenant scope from the validated access token, so the frontend never sends a tenant identifier. Selecting a listed document opens the existing document status, version-history, replacement, and deletion workflow. Upload, replacement, and deletion refresh the list from the backend. Deletion uses an in-page keyboard-accessible confirmation step and treats the backend's `204 No Content` response as success. A successful deletion immediately clears the detail view; authoritative physical cleanup remains asynchronous on the backend.
