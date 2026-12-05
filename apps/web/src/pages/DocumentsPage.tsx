import { useState } from "react";
import type { ApiClient } from "../api/client";
import type { DocumentResponse } from "../api/types";
import { ErrorState } from "../components/AsyncState";

export function DocumentsPage({ api }: { api: ApiClient }) {
  const [documentId, setDocumentId] = useState("");
  const [document, setDocument] = useState<DocumentResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);

  async function lookup(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!documentId.trim()) return;
    setLoading(true);
    setError(null);
    try {
      setDocument(await api.getDocument(documentId.trim()));
    } catch (caught) {
      setDocument(null);
      setError(caught instanceof Error ? caught.message : "Unable to load document");
    } finally {
      setLoading(false);
    }
  }

  return (
    <section>
      <div className="page-heading">
        <div>
          <p className="eyebrow">Lifecycle state</p>
          <h2>Documents</h2>
        </div>
        <span className="muted">Listing is not available in the current API.</span>
      </div>
      <div className="card">
        <h3>Look up a document</h3>
        <form className="inline-form" onSubmit={lookup}>
          <label className="sr-only" htmlFor="document-id">Document ID</label>
          <input id="document-id" onChange={(event) => setDocumentId(event.target.value)} placeholder="Document UUID" value={documentId} />
          <button disabled={loading || !documentId.trim()} type="submit">{loading ? "Loading…" : "Look up"}</button>
        </form>
        {error && <ErrorState message={error} />}
        {!loading && !error && !document && <p className="state empty-state">Enter a document ID to inspect its lifecycle status.</p>}
        {document && (
          <dl className="details-grid">
            <div><dt>Status</dt><dd>{document.update_status}</dd></div>
            <div><dt>Desired version</dt><dd>{document.desired_version}</dd></div>
            <div><dt>Active version</dt><dd>{document.active_version ?? "None"}</dd></div>
            <div><dt>Document ID</dt><dd className="mono">{document.document_id}</dd></div>
          </dl>
        )}
      </div>
      <div className="callout">
        <strong>Milestone scope</strong>
        <p>Upload, replacement, version history, job status, and deletion are available through the typed API client. Full document management screens are planned for a later milestone.</p>
      </div>
    </section>
  );
}
