# RAG Reliability Lab web foundation

This is the Phase 6, Milestone 2 React + TypeScript frontend. It extends the Milestone 1 shell and typed API client with usable document upload, ingestion tracking, known-ID lookup, version history, replacement, and deletion workflows. Search and chat remain shell-level interactions for a later milestone.

## Development

From `apps/web/`:

```bash
npm install
npm run dev
```

The API base URL is configured with `VITE_API_BASE_URL`. It defaults to an empty string, which uses the browser's current origin:

```bash
VITE_API_BASE_URL=http://localhost:8000 npm run dev
```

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
- `GET /api/v1/documents/{document_id}`
- `PUT /api/v1/documents/{document_id}` with a PDF multipart field named `file`
- `GET /api/v1/documents/{document_id}/versions`
- `DELETE /api/v1/documents/{document_id}`
- `GET /api/v1/jobs/{job_id}`
- `POST /api/v1/search`
- `POST /api/v1/chat`

There is currently no document-list endpoint. The Documents page therefore requires a known document UUID and explicitly reports that limitation. The API client does not invent a listing route or provide production mock data.

Protected routes use the backend's shared authentication dependency. In local development, the backend's explicit development auth mode supplies its fixed development principal. In production, callers must supply a verified bearer JWT. This frontend does not implement login and does not persist credentials.

Authentication is an injectable `AccessTokenProvider` function. The application currently uses the default provider, which returns no token; an embedding application can construct `ApiClient` with an async provider that obtains a token through its own session mechanism. Tokens are kept out of localStorage and are never hardcoded.

The backend returns HTTP 202 for upload and replacement because indexing is not assumed to be immediate. The Documents workflow displays the returned identifiers and polls job status. Search and chat responses are rendered only from the response contracts, including insufficient-evidence and abstained statuses.

Milestone 2 adds a Documents workflow that validates PDF MIME type, the `%PDF-` signature, and the backend's 10 MiB limit before upload. Upload and replacement use XMLHttpRequest when a progress callback is requested so the UI can show progress; the typed client retains its fetch path for callers that do not request progress. Ingestion status polls with one abortable loop, bounded exponential intervals, and terminal handling for `completed`, `failed`, and `canceled`. Unmounting aborts the current request and clears the pending timer.

The interface continues to require a known document UUID because the backend does not expose a document-list route. Deletion uses an in-page keyboard-accessible confirmation step and treats the backend's `204 No Content` response as success. A successful deletion immediately clears the detail view; authoritative physical cleanup remains asynchronous on the backend.
