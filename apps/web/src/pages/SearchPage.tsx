import { useState } from "react";
import type { ApiClient } from "../api/client";
import type { SearchResponse } from "../api/types";
import { EmptyState, ErrorState } from "../components/AsyncState";

export function SearchPage({ api }: { api: ApiClient }) {
  const [query, setQuery] = useState("");
  const [result, setResult] = useState<SearchResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);

  async function submit(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!query.trim()) return;
    setLoading(true); setError(null);
    try { setResult(await api.search({ query: query.trim() })); }
    catch (caught) { setResult(null); setError(caught instanceof Error ? caught.message : "Search failed"); }
    finally { setLoading(false); }
  }

  return <section><div className="page-heading"><div><p className="eyebrow">Semantic retrieval</p><h2>Search</h2></div></div><div className="card"><form className="inline-form" onSubmit={submit}><label className="sr-only" htmlFor="search-query">Search query</label><input id="search-query" onChange={(event) => setQuery(event.target.value)} placeholder="Ask about indexed documents" value={query} /><button disabled={loading || !query.trim()} type="submit">{loading ? "Searching…" : "Search"}</button></form>{error && <ErrorState message={error} />}{!loading && !error && !result && <EmptyState>Search results will appear here.</EmptyState>}{result && result.evidence.length === 0 && <EmptyState>{result.reason ?? "No supported evidence was found."}</EmptyState>}{result && result.evidence.length > 0 && <div className="evidence-list">{result.evidence.map((item) => <article className="evidence" key={`${item.document_id}-${item.version}-${item.chunk_index}`}><div className="evidence-meta">v{item.version} · page {item.page_number} · score {item.score.toFixed(3)}</div><p>{item.text}</p></article>)}</div>}</div></section>;
}
