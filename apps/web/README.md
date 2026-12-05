# RAG Reliability Lab web foundation

This is the Phase 6, Milestone 1 React + TypeScript frontend foundation. It provides a small application shell, typed API client, and minimal lookup/search/chat interactions. Full document management and chat experiences are intentionally deferred.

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

The backend returns HTTP 202 for upload and replacement because indexing is not assumed to be immediate. Job polling is supported by the client but a dedicated polling UI is deferred. Search and chat responses are rendered only from the response contracts, including insufficient-evidence and abstained statuses.
