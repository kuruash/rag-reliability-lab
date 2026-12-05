import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import type { ApiClient } from "../api/client";
import type { ChatResponse } from "../api/types";
import { ChatPage } from "./ChatPage";

const groundedResponse: ChatResponse = {
  answer: "The policy requires annual review [C1].",
  citations: [{ citation_id: "[C1]", document_id: "document-1", version: 3, page_number: 12, chunk_index: 4 }],
  status: "grounded",
  reason: null,
};

function api(overrides: Partial<Record<keyof ApiClient, unknown>> = {}) {
  return {
    chat: vi.fn().mockResolvedValue(groundedResponse),
    ...overrides,
  } as unknown as ApiClient;
}

async function ask(user: ReturnType<typeof userEvent.setup>, question = "What is the review period?") {
  await user.type(screen.getByLabelText("Question"), question);
  await user.click(screen.getByRole("button", { name: "Ask" }));
}

describe("ChatPage", () => {
  it("renders a grounded answer with clickable citation metadata", async () => {
    const user = userEvent.setup();
    const client = api();
    render(<ChatPage api={client} />);
    await ask(user);

    expect(await screen.findByText("The policy requires annual review [C1].")).toBeInTheDocument();
    expect(screen.getByText("Grounded answer")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "[C1]" })).toHaveAttribute("href", "#chat-citation--C1--0");
    expect(screen.getByText("document-1")).toBeInTheDocument();
    expect(screen.getByText(/version 3, page 12, chunk 4/)).toBeInTheDocument();
  });

  it("renders abstention when evidence changes during generation", async () => {
    const user = userEvent.setup();
    const client = api({
      chat: vi.fn().mockResolvedValue({
        answer: "I could not return an answer because the supporting evidence changed.",
        citations: [],
        status: "abstained",
        reason: "evidence_changed_during_generation",
      } satisfies ChatResponse),
    });
    render(<ChatPage api={client} />);
    await ask(user, "What changed?");
    expect(await screen.findByText("Answer withheld")).toBeInTheDocument();
    expect(screen.getByText(/supporting evidence changed during generation/)).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Cited source material" })).not.toBeInTheDocument();
  });

  it("renders insufficient evidence and API errors", async () => {
    const user = userEvent.setup();
    const client = api({
      chat: vi.fn()
        .mockResolvedValueOnce({ answer: "I do not have enough validated evidence.", citations: [], status: "insufficient_evidence", reason: "no_valid_evidence" } satisfies ChatResponse)
        .mockRejectedValueOnce(new Error("chat unavailable")),
    });
    render(<ChatPage api={client} />);
    await ask(user, "First question");
    expect(await screen.findByText("Insufficient evidence")).toBeInTheDocument();
    await user.clear(screen.getByLabelText("Question"));
    await ask(user, "Second question");
    expect(await screen.findByRole("alert")).toHaveTextContent("chat unavailable");
  });
});
