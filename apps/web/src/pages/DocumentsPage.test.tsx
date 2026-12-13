import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { ApiError, type ApiClient } from "../api/client";
import type { DocumentListResponse, DocumentResponse, DocumentVersionHistoryResponse, JobResponse } from "../api/types";
import { DocumentsPage } from "./DocumentsPage";

const document: DocumentResponse = {
  document_id: "document-1", desired_version: 1, active_version: 1, deleted_at: null, update_status: "current",
};
const versions: DocumentVersionHistoryResponse = {
  document_id: "document-1", items: [{ document_id: "document-1", version: 1, status: "active", object_key: "documents/document-1/versions/1/source.pdf", sha256: "hash", created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z" }], total: 1, limit: 50, offset: 0,
};
const completedJob: JobResponse = {
  job_id: "job-1", document_id: "document-1", version: 1, status: "completed", attempts: 1,
  last_error: null, next_attempt_at: null, started_at: null, completed_at: "2026-01-01T00:00:01Z", failed_at: null, canceled_at: null, created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:01Z",
};
const listedDocument: DocumentListResponse = {
  items: [{
    document_id: "document-1", name: "policy.pdf", desired_version: 1, active_version: 1,
    update_status: "current", indexing_status: "completed", job_id: "job-1",
    created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:01Z",
  }],
  next_cursor: null,
};

function api(overrides: Partial<Record<keyof ApiClient, unknown>> = {}) {
  return {
    listDocuments: vi.fn().mockResolvedValue(listedDocument),
    getDocument: vi.fn().mockResolvedValue(document),
    listDocumentVersions: vi.fn().mockResolvedValue(versions),
    uploadDocument: vi.fn().mockResolvedValue({ document_id: "document-1", version: 1, status: "pending", job_id: "job-1" }),
    replaceDocument: vi.fn().mockResolvedValue({ document_id: "document-1", version: 2, status: "pending", job_id: "job-2", object_key: "key", sha256: "hash", created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z" }),
    getJob: vi.fn().mockResolvedValue(completedJob),
    deleteDocument: vi.fn().mockResolvedValue(undefined),
    ...overrides,
  } as unknown as ApiClient;
}

function pdfFile(name = "policy.pdf") {
  return new File(["%PDF-1.7\nbody"], name, { type: "application/pdf" });
}

async function lookup(user: ReturnType<typeof userEvent.setup>) {
  await user.type(screen.getByLabelText("Document ID"), "document-1");
  await user.click(screen.getByRole("button", { name: "Look up" }));
  await screen.findByText("Version 1");
}

describe("DocumentsPage", () => {
  it("loads documents and opens the existing detail workflow", async () => {
    const user = userEvent.setup();
    const client = api();
    render(<DocumentsPage api={client} />);
    expect(await screen.findByText("policy.pdf")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Open" }));
    expect(await screen.findByText("Version 1")).toBeInTheDocument();
    expect(client.getDocument).toHaveBeenCalledWith("document-1", expect.any(AbortSignal));
  });

  it("loads another page using the returned cursor without duplicate records or cursor loops", async () => {
    const user = userEvent.setup();
    const secondPage: DocumentListResponse = {
      items: [{ ...listedDocument.items[0], document_id: "document-2", name: "second.pdf", job_id: null, indexing_status: null }],
      next_cursor: null,
    };
    const listDocuments = vi.fn().mockResolvedValueOnce({ ...listedDocument, next_cursor: "next-page" }).mockResolvedValueOnce({ ...secondPage, items: [listedDocument.items[0], secondPage.items[0]], next_cursor: "next-page" });
    const client = api({ listDocuments });
    render(<DocumentsPage api={client} />);
    expect(await screen.findByText("policy.pdf")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Load more" }));
    expect(await screen.findByText("second.pdf")).toBeInTheDocument();
    expect(listDocuments).toHaveBeenLastCalledWith({ limit: 50, cursor: "next-page", signal: expect.any(AbortSignal) });
    expect(screen.getAllByRole("listitem")).toHaveLength(2);
    expect(screen.queryByRole("button", { name: "Load more" })).not.toBeInTheDocument();
  });

  it("shows the empty and unauthorized list states", async () => {
    const emptyClient = api({ listDocuments: vi.fn().mockResolvedValue({ items: [], next_cursor: null }) });
    const { unmount } = render(<DocumentsPage api={emptyClient} />);
    expect(await screen.findByText("No documents have been uploaded yet.")).toBeInTheDocument();
    unmount();

    const unauthorizedClient = api({ listDocuments: vi.fn().mockRejectedValue(new ApiError("unauthorized", 401)) });
    const { unmount: unmountUnauthorized } = render(<DocumentsPage api={unauthorizedClient} />);
    expect(await screen.findByRole("alert")).toHaveTextContent("Your session is no longer authorized. Please sign in again.");
    unmountUnauthorized();

    const forbiddenClient = api({ listDocuments: vi.fn().mockRejectedValue(new ApiError("forbidden", 403)) });
    render(<DocumentsPage api={forbiddenClient} />);
    expect(await screen.findByRole("alert")).toHaveTextContent("Your account is not authorized for this RAG workspace.");
  });

  it("shows successful upload identifiers and completed job status", async () => {
    const user = userEvent.setup();
    const client = api();
    render(<DocumentsPage api={client} />);
    await user.upload(screen.getByLabelText("PDF file"), pdfFile());
    expect(await screen.findByText("Upload accepted for indexing.")).toBeInTheDocument();
    expect(screen.getAllByText("document-1").length).toBeGreaterThan(0);
    expect(await screen.findByText("Completed")).toBeInTheDocument();
    expect(client.listDocuments).toHaveBeenCalledTimes(2);
  });

  it("shows failed upload feedback", async () => {
    const user = userEvent.setup();
    const client = api({ uploadDocument: vi.fn().mockRejectedValue(new Error("object storage is unavailable")) });
    render(<DocumentsPage api={client} />);
    await user.upload(screen.getByLabelText("PDF file"), pdfFile());
    expect(await screen.findByRole("alert")).toHaveTextContent("object storage is unavailable");
  });

  it("shows a missing document error", async () => {
    const user = userEvent.setup();
    const client = api({ getDocument: vi.fn().mockRejectedValue(new Error("document not found")) });
    render(<DocumentsPage api={client} />);
    await user.type(screen.getByLabelText("Document ID"), "missing");
    await user.click(screen.getByRole("button", { name: /look up|loading/i }));
    expect(await screen.findByRole("alert")).toHaveTextContent("document not found");
  });

  it("keeps document details visible when version history fails", async () => {
    const user = userEvent.setup();
    const client = api({ listDocumentVersions: vi.fn().mockRejectedValue(new Error("version service unavailable")) });
    render(<DocumentsPage api={client} />);
    await user.type(screen.getByLabelText("Document ID"), "document-1");
    await user.click(screen.getByRole("button", { name: /look up|loading/i }));
    expect((await screen.findAllByText("document-1")).length).toBeGreaterThan(0);
    expect(screen.getByRole("alert")).toHaveTextContent("version service unavailable");
  });

  it("does not let an older lookup overwrite the newer document", async () => {
    const user = userEvent.setup();
    const firstDocument = { ...document, document_id: "first" };
    const secondDocument = { ...document, document_id: "second" };
    let resolveFirst: ((value: DocumentResponse) => void) | undefined;
    const getDocument = vi.fn((id: string) => id === "first"
      ? new Promise<DocumentResponse>((resolve) => { resolveFirst = resolve; })
      : Promise.resolve(secondDocument));
    const client = api({ getDocument, listDocumentVersions: vi.fn().mockResolvedValue(versions) });
    render(<DocumentsPage api={client} />);
    const input = screen.getByLabelText("Document ID");
    await user.type(input, "first");
    await user.click(screen.getByRole("button", { name: /look up|loading/i }));
    await user.clear(input);
    await user.type(input, "second");
    await user.click(screen.getByRole("button", { name: /look up|loading/i }));
    expect(await screen.findByText("second")).toBeInTheDocument();
    resolveFirst?.(firstDocument);
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(screen.getByText("second")).toBeInTheDocument();
    expect(screen.queryByText("first")).not.toBeInTheDocument();
  });

  it("refreshes versions after replacement", async () => {
    const user = userEvent.setup();
    const replacementVersions = { ...versions, items: [...versions.items, { ...versions.items[0], version: 2, status: "pending" }] };
    const client = api({ listDocumentVersions: vi.fn().mockResolvedValueOnce(versions).mockResolvedValueOnce(replacementVersions) });
    render(<DocumentsPage api={client} />);
    await lookup(user);
    await user.upload(screen.getByLabelText("Replacement PDF file"), pdfFile("replacement.pdf"));
    expect(await screen.findByText("Version 2")).toBeInTheDocument();
    expect(client.replaceDocument).toHaveBeenCalledWith("document-1", expect.any(File), expect.any(Object));
    expect(client.listDocuments).toHaveBeenCalledTimes(2);
  });

  it("requires deletion confirmation and reports deletion failure", async () => {
    const user = userEvent.setup();
    const client = api({ deleteDocument: vi.fn().mockRejectedValue(new Error("delete unavailable")) });
    render(<DocumentsPage api={client} />);
    await lookup(user);
    await user.click(screen.getByRole("button", { name: "Delete document" }));
    expect(screen.getByRole("alertdialog", { name: "Confirm document deletion" })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Confirm deletion" }));
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("delete unavailable"));
    expect(screen.getByText("Version 1")).toBeInTheDocument();
  });

  it("refreshes the list after deletion", async () => {
    const user = userEvent.setup();
    const client = api();
    render(<DocumentsPage api={client} />);
    await user.click(await screen.findByRole("button", { name: "Open" }));
    await screen.findByText("Version 1");
    await user.click(screen.getByRole("button", { name: "Delete document" }));
    await user.click(screen.getByRole("button", { name: "Confirm deletion" }));
    await waitFor(() => expect(client.deleteDocument).toHaveBeenCalledWith("document-1"));
    expect(client.listDocuments).toHaveBeenCalledTimes(2);
  });
});
