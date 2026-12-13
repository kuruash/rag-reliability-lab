import { describe, expect, it, vi } from "vitest";
import { ApiClient } from "./client";

describe("ApiClient", () => {
  it("lists tenant-scoped documents with the opaque pagination cursor", async () => {
    const response = {
      items: [{
        document_id: "document-1", name: "policy.pdf", desired_version: 2, active_version: 1,
        update_status: "update_pending", indexing_status: "processing", job_id: "job-2",
        created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-02T00:00:00Z",
      }],
      next_cursor: "opaque-cursor",
    };
    const fetchImpl = vi.fn<typeof fetch>().mockResolvedValue(new Response(JSON.stringify(response), { status: 200 }));
    const client = new ApiClient({ baseUrl: "http://api.test", fetchImpl });
    await expect(client.listDocuments({ limit: 1, cursor: "previous-cursor" })).resolves.toEqual(response);
    expect(fetchImpl).toHaveBeenCalledWith(
      "http://api.test/api/v1/documents?limit=1&cursor=previous-cursor",
      expect.objectContaining({ method: "GET" }),
    );
  });

  it("rejects malformed document list response shapes", async () => {
    const fetchImpl = vi.fn<typeof fetch>().mockResolvedValue(new Response(JSON.stringify({ items: [{}], next_cursor: null }), { status: 200 }));
    await expect(new ApiClient({ fetchImpl }).listDocuments()).rejects.toMatchObject({ message: "Invalid document list response", status: 0 });
  });

  it("sends the injected bearer token and typed JSON payload", async () => {
    const fetchImpl = vi.fn<typeof fetch>().mockResolvedValue(new Response(JSON.stringify({ evidence: [], reason: null }), { status: 200 }));
    const client = new ApiClient({ baseUrl: "http://api.test/", accessTokenProvider: () => "test-token", fetchImpl });
    await client.search({ query: "retention", top_k: 3 });
    expect(fetchImpl).toHaveBeenCalledWith("http://api.test/api/v1/search", expect.objectContaining({ method: "POST" }));
    const request = fetchImpl.mock.calls[0]?.[1];
    expect(new Headers(request?.headers).get("Authorization")).toBe("Bearer test-token");
    expect(await new Response(request?.body).json()).toEqual({ query: "retention", top_k: 3 });
  });

  it("rejects malformed search and chat response shapes", async () => {
    const fetchImpl = vi.fn<typeof fetch>()
      .mockResolvedValueOnce(new Response(JSON.stringify({ evidence: [{ text: "missing fields" }], reason: null }), { status: 200 }))
      .mockResolvedValueOnce(new Response(JSON.stringify({ answer: "answer", citations: [], status: "unknown", reason: null }), { status: 200 }));
    const client = new ApiClient({ fetchImpl });
    await expect(client.search({ query: "query" })).rejects.toMatchObject({ message: "Invalid search response", status: 0 });
    await expect(client.chat({ question: "question" })).rejects.toMatchObject({ message: "Invalid chat response", status: 0 });
  });

  it("does not add authorization to the public health endpoint", async () => {
    const fetchImpl = vi.fn<typeof fetch>().mockResolvedValue(new Response(JSON.stringify({ status: "ok" }), { status: 200 }));
    const client = new ApiClient({ accessTokenProvider: () => "should-not-be-used", fetchImpl });
    await expect(client.health()).resolves.toEqual({ status: "ok" });
    expect(new Headers(fetchImpl.mock.calls[0]?.[1]?.headers).has("Authorization")).toBe(false);
  });

  it("binds the native fetch used by job polling to globalThis", async () => {
    const nativeFetch = vi.fn(function (this: unknown) {
      expect(this).toBe(globalThis);
      return Promise.resolve(new Response(JSON.stringify({ status: "completed" }), { status: 200 }));
    });
    vi.stubGlobal("fetch", nativeFetch);
    try {
      await expect(new ApiClient().getJob("job-1")).resolves.toEqual({ status: "completed" });
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("turns FastAPI error details into ApiError", async () => {
    const fetchImpl = vi.fn<typeof fetch>().mockResolvedValue(new Response(JSON.stringify({ detail: "document not found" }), { status: 404 }));
    await expect(new ApiClient({ fetchImpl }).getDocument("missing")).rejects.toMatchObject({ status: 404, message: "document not found" });
  });

  it("accepts the document deletion 204 response without parsing JSON", async () => {
    const fetchImpl = vi.fn<typeof fetch>().mockResolvedValue(new Response(null, { status: 204 }));
    await expect(new ApiClient({ fetchImpl }).deleteDocument("document-1")).resolves.toBeUndefined();
    expect(fetchImpl).toHaveBeenCalledWith("/api/v1/documents/document-1", expect.objectContaining({ method: "DELETE" }));
  });
});
