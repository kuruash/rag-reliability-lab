import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import type { ApiClient } from "../api/client";
import type { SearchResponse } from "../api/types";
import { SearchPage } from "./SearchPage";

const evidenceResponse: SearchResponse = {
  evidence: [{
    document_id: "document-1",
    version: 3,
    page_number: 12,
    chunk_index: 4,
    text: "Retention is reviewed annually.",
    score: 0.87654,
  }],
  reason: null,
};

function api(overrides: Partial<Record<keyof ApiClient, unknown>> = {}) {
  return {
    search: vi.fn().mockResolvedValue(evidenceResponse),
    ...overrides,
  } as unknown as ApiClient;
}

describe("SearchPage", () => {
  it("renders returned evidence metadata and text", async () => {
    const user = userEvent.setup();
    const client = api();
    render(<SearchPage api={client} />);
    await user.type(screen.getByLabelText("Search query"), "retention");
    await user.click(screen.getByRole("button", { name: "Search" }));

    expect(await screen.findByText("Retention is reviewed annually.")).toBeInTheDocument();
    expect(screen.getByText("document-1")).toBeInTheDocument();
    expect(screen.getByText("Version 3")).toBeInTheDocument();
    expect(screen.getByText("Page 12")).toBeInTheDocument();
    expect(screen.getByText("Relevance 0.877")).toBeInTheDocument();
    expect(client.search).toHaveBeenCalledWith({ query: "retention" }, expect.any(AbortSignal));
  });

  it("shows an API error", async () => {
    const user = userEvent.setup();
    const client = api({ search: vi.fn().mockRejectedValue(new Error("search unavailable")) });
    render(<SearchPage api={client} />);
    await user.type(screen.getByLabelText("Search query"), "anything");
    await user.click(screen.getByRole("button", { name: "Search" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("search unavailable");
  });

  it("supports cancellation", async () => {
    const user = userEvent.setup();
    let signal: AbortSignal | undefined;
    const pendingClient = api({
      search: vi.fn((_payload: unknown, requestSignal: AbortSignal) => {
        signal = requestSignal;
        return new Promise<SearchResponse>(() => {});
      }),
    });
    render(<SearchPage api={pendingClient} />);
    await user.type(screen.getByLabelText("Search query"), "cancel me");
    await user.click(screen.getByRole("button", { name: "Search" }));
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(signal?.aborted).toBe(true);
  });

  it("does not let an older response overwrite a newer query", async () => {
    const user = userEvent.setup();
    let resolveFirst: ((response: SearchResponse) => void) | undefined;
    const firstResponse: SearchResponse = { evidence: [{ ...evidenceResponse.evidence[0], text: "Older result" }], reason: null };
    const client = api({
      search: vi.fn((payload: { query: string }) => payload.query === "first"
        ? new Promise<SearchResponse>((resolve) => { resolveFirst = resolve; })
        : Promise.resolve(evidenceResponse)),
    });
    render(<SearchPage api={client} />);
    const input = screen.getByLabelText("Search query");
    await user.type(input, "first");
    await user.click(screen.getByRole("button", { name: "Search" }));
    await user.clear(input);
    await user.type(input, "second");
    await user.click(screen.getByRole("button", { name: /search|searching/i }));
    expect(await screen.findByText("Retention is reviewed annually.")).toBeInTheDocument();
    resolveFirst?.(firstResponse);
    await waitFor(() => expect(screen.queryByText("Older result")).not.toBeInTheDocument());
  });
});
