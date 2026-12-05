# RAG Reliability Lab web application

This is the Phase 6 React + TypeScript frontend. It provides document workflows from Milestone 2 plus semantic search and grounded chat from Milestone 3.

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

Search sends `{ query, top_k? }` to `POST /api/v1/search` and renders the returned evidence text with its document ID, version, page, chunk, and actual relevance score. Empty results use the backend's optional `reason` without fabricating evidence.

Chat sends `{ question, top_k? }` to `POST /api/v1/chat`. Grounded answers render separately from citation metadata. Citation links identify the returned citation ID and document/version/page/chunk; the chat contract does not return source text, so the frontend does not invent or duplicate it. `insufficient_evidence` and `abstained` responses are shown as non-grounded outcomes. The special `evidence_changed_during_generation` reason is explained as an abstention and does not display citations.

Search and chat requests use an `AbortController`, cancel controls, and request sequence guards. A new submission aborts the previous request, unmounting aborts the active request, and late responses cannot replace a newer result. API errors are displayed as returned by the typed client without exposing access tokens.

Milestone 2 adds a Documents workflow that validates PDF MIME type, the `%PDF-` signature, and the backend's 10 MiB limit before upload. Upload and replacement use XMLHttpRequest when a progress callback is requested so the UI can show progress; the typed client retains its fetch path for callers that do not request progress. Ingestion status polls with one abortable loop, bounded exponential intervals, and terminal handling for `completed`, `failed`, and `canceled`. Unmounting aborts the current request and clears the pending timer.

The interface continues to require a known document UUID because the backend does not expose a document-list route. Deletion uses an in-page keyboard-accessible confirmation step and treats the backend's `204 No Content` response as success. A successful deletion immediately clears the detail view; authoritative physical cleanup remains asynchronous on the backend.
