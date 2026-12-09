import { useEffect, useRef, useState } from "react";
import type { ApiClient } from "../api/client";
import type { SearchResponse } from "../api/types";
import { authAwareErrorMessage } from "../auth/errors";
import { EmptyState, ErrorState, LoadingState } from "../components/AsyncState";

function isAbortError(caught: unknown): boolean {
  return caught instanceof DOMException && caught.name === "AbortError";
}

export function SearchPage({ api }: { api: ApiClient }) {
  const [query, setQuery] = useState("");
  const [result, setResult] = useState<SearchResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const controllerRef = useRef<AbortController | null>(null);
  const requestSequenceRef = useRef(0);

  useEffect(() => () => {
    requestSequenceRef.current += 1;
    controllerRef.current?.abort();
    controllerRef.current = null;
  }, []);

  async function submit(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const normalizedQuery = query.trim();
    if (!normalizedQuery) return;
    const requestSequence = ++requestSequenceRef.current;
    controllerRef.current?.abort();
    const controller = new AbortController();
    controllerRef.current = controller;
    setLoading(true);
    setError(null);
    setResult(null);
    try {
      const response = await api.search({ query: normalizedQuery }, controller.signal);
      if (controller.signal.aborted || requestSequence !== requestSequenceRef.current) return;
      setResult(response);
    } catch (caught) {
      if (controller.signal.aborted || requestSequence !== requestSequenceRef.current || isAbortError(caught)) return;
      setError(authAwareErrorMessage(caught, "Search failed."));
    } finally {
      if (requestSequence === requestSequenceRef.current) {
        controllerRef.current = null;
        setLoading(false);
      }
    }
  }

  function cancelSearch() {
    requestSequenceRef.current += 1;
    controllerRef.current?.abort();
    controllerRef.current = null;
    setLoading(false);
  }

  return (
    <section>
      <div className="page-heading">
        <div><p className="eyebrow">Semantic retrieval</p><h2>Search</h2></div>
        <span className="muted">Validated evidence from active document versions</span>
      </div>
      <div className="card">
        <h3>Search indexed documents</h3>
        <form className="inline-form" onSubmit={(event) => void submit(event)}>
          <label className="sr-only" htmlFor="search-query">Search query</label>
          <input id="search-query" onChange={(event) => setQuery(event.target.value)} placeholder="Ask about indexed documents" value={query} />
          <button disabled={!query.trim()} type="submit">{loading ? "Searching…" : "Search"}</button>
          {loading && <button onClick={cancelSearch} type="button">Cancel</button>}
        </form>
        {loading && <LoadingState label="Searching validated evidence…" />}
        {error && <ErrorState message={error} />}
        {!loading && !error && !result && <EmptyState>Search results will appear here.</EmptyState>}
        {!loading && result && result.evidence.length === 0 && <EmptyState>{result.reason ?? "No supported evidence was found."}</EmptyState>}
        {!loading && result && result.evidence.length > 0 && (
          <div aria-label="Search evidence" className="evidence-list" role="list">
            {result.evidence.map((item, index) => (
              <article className="evidence" id={`search-evidence-${index}`} key={`${item.document_id}-${item.version}-${item.chunk_index}-${index}`} role="listitem">
                <div className="evidence-meta">
                  <span className="mono">{item.document_id}</span>
                  <span>Version {item.version}</span>
                  <span>Page {item.page_number}</span>
                  <span>Chunk {item.chunk_index}</span>
                  <span>Relevance {item.score.toFixed(3)}</span>
                </div>
                <p>{item.text}</p>
              </article>
            ))}
          </div>
        )}
      </div>
    </section>
  );
}
