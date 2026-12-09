import { useEffect, useRef, useState } from "react";
import type { ApiClient } from "../api/client";
import type { ChatResponse } from "../api/types";
import { authAwareErrorMessage } from "../auth/errors";
import { EmptyState, ErrorState, LoadingState } from "../components/AsyncState";

function isAbortError(caught: unknown): boolean {
  return caught instanceof DOMException && caught.name === "AbortError";
}

function statusLabel(status: ChatResponse["status"]): string {
  if (status === "insufficient_evidence") return "Insufficient evidence";
  if (status === "abstained") return "Answer withheld";
  return "Grounded answer";
}

function reasonLabel(reason: string | null): string | null {
  if (reason === "evidence_changed_during_generation") {
    return "The supporting evidence changed during generation, so no grounded answer was returned.";
  }
  return reason;
}

function citationAnchor(citationId: string, index: number): string {
  const safeId = citationId.replace(/[^a-zA-Z0-9_-]/g, "-");
  return `chat-citation-${safeId}-${index}`;
}

export function ChatPage({ api }: { api: ApiClient }) {
  const [question, setQuestion] = useState("");
  const [result, setResult] = useState<ChatResponse | null>(null);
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
    const normalizedQuestion = question.trim();
    if (!normalizedQuestion) return;
    const requestSequence = ++requestSequenceRef.current;
    controllerRef.current?.abort();
    const controller = new AbortController();
    controllerRef.current = controller;
    setLoading(true);
    setError(null);
    setResult(null);
    try {
      const response = await api.chat({ question: normalizedQuestion }, controller.signal);
      if (controller.signal.aborted || requestSequence !== requestSequenceRef.current) return;
      setResult(response);
    } catch (caught) {
      if (controller.signal.aborted || requestSequence !== requestSequenceRef.current || isAbortError(caught)) return;
      setError(authAwareErrorMessage(caught, "Chat request failed."));
    } finally {
      if (requestSequence === requestSequenceRef.current) {
        controllerRef.current = null;
        setLoading(false);
      }
    }
  }

  function cancelChat() {
    requestSequenceRef.current += 1;
    controllerRef.current?.abort();
    controllerRef.current = null;
    setLoading(false);
  }

  return (
    <section>
      <div className="page-heading">
        <div><p className="eyebrow">Evidence-grounded answers</p><h2>Chat</h2></div>
        <span className="muted">Answers are limited to validated evidence</span>
      </div>
      <div className="card">
        <h3>Ask about indexed documents</h3>
        <form onSubmit={(event) => void submit(event)}>
          <label htmlFor="chat-question">Question</label>
          <textarea id="chat-question" onChange={(event) => setQuestion(event.target.value)} placeholder="Ask a question about the indexed corpus" rows={4} value={question} />
          <div className="action-row">
            <button disabled={!question.trim()} type="submit">{loading ? "Thinking…" : "Ask"}</button>
            {loading && <button onClick={cancelChat} type="button">Cancel</button>}
          </div>
        </form>
        {loading && <LoadingState label="Retrieving evidence and generating an answer…" />}
        {error && <ErrorState message={error} />}
        {!loading && !error && !result && <EmptyState>Your grounded answer will appear here.</EmptyState>}
        {!loading && result && (
          <div className="answer" aria-live="polite">
            <div className="answer-heading">
              <h3>Answer</h3>
              <span className={`status status-${result.status}`}>{statusLabel(result.status)}</span>
            </div>
            <div className="answer-copy"><p>{result.answer}</p></div>
            {reasonLabel(result.reason) && <p className="notice">{reasonLabel(result.reason)}</p>}
            {result.citations.length > 0 && (
              <section aria-label="Cited source material" className="citation-section">
                <h4>Sources cited by the answer</h4>
                <p className="muted">The API returned citation metadata for these validated evidence items. Source text is shown only when returned by the search endpoint.</p>
                <ol className="citation-list">
                  {result.citations.map((citation, index) => {
                    const anchor = citationAnchor(citation.citation_id, index);
                    return (
                      <li id={anchor} key={anchor}>
                        <a href={`#${anchor}`}>{citation.citation_id}</a>
                        <span>Document <span className="mono">{citation.document_id}</span>, version {citation.version}, page {citation.page_number}, chunk {citation.chunk_index}</span>
                      </li>
                    );
                  })}
                </ol>
              </section>
            )}
          </div>
        )}
      </div>
    </section>
  );
}
