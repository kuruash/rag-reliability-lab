import { useState } from "react";
import type { ApiClient } from "../api/client";
import type { ChatResponse } from "../api/types";
import { EmptyState, ErrorState } from "../components/AsyncState";

export function ChatPage({ api }: { api: ApiClient }) {
  const [question, setQuestion] = useState("");
  const [result, setResult] = useState<ChatResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);

  async function submit(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!question.trim()) return;
    setLoading(true); setError(null);
    try { setResult(await api.chat({ question: question.trim() })); }
    catch (caught) { setResult(null); setError(caught instanceof Error ? caught.message : "Chat request failed"); }
    finally { setLoading(false); }
  }

  return <section><div className="page-heading"><div><p className="eyebrow">Evidence-grounded answers</p><h2>Chat</h2></div></div><div className="card"><form onSubmit={submit}><label htmlFor="chat-question">Question</label><textarea id="chat-question" onChange={(event) => setQuestion(event.target.value)} placeholder="Ask a question about the indexed corpus" rows={4} value={question} /><button disabled={loading || !question.trim()} type="submit">{loading ? "Thinking…" : "Ask"}</button></form>{error && <ErrorState message={error} />}{!loading && !error && !result && <EmptyState>Your grounded answer will appear here.</EmptyState>}{result && <div className="answer"><span className={`status status-${result.status}`}>{result.status.replace("_", " ")}</span><p>{result.answer}</p>{result.reason && <p className="muted">{result.reason}</p>}{result.citations.length > 0 && <p className="muted">Citations: {result.citations.map((citation) => citation.citation_id).join(", ")}</p>}</div>}</div></section>;
}
