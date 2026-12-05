import { describe, expect, it, vi } from "vitest";
import { ApiClient } from "./client";

describe("ApiClient", () => {
  it("sends the injected bearer token and typed JSON payload", async () => {
    const fetchImpl = vi.fn<typeof fetch>().mockResolvedValue(new Response(JSON.stringify({ evidence: [], reason: null }), { status: 200 }));
    const client = new ApiClient({ baseUrl: "http://api.test/", accessTokenProvider: () => "test-token", fetchImpl });
    await client.search({ query: "retention", top_k: 3 });
    expect(fetchImpl).toHaveBeenCalledWith("http://api.test/api/v1/search", expect.objectContaining({ method: "POST" }));
    const request = fetchImpl.mock.calls[0]?.[1];
    expect(new Headers(request?.headers).get("Authorization")).toBe("Bearer test-token");
    expect(await new Response(request?.body).json()).toEqual({ query: "retention", top_k: 3 });
  });

  it("does not add authorization to the public health endpoint", async () => {
    const fetchImpl = vi.fn<typeof fetch>().mockResolvedValue(new Response(JSON.stringify({ status: "ok" }), { status: 200 }));
    const client = new ApiClient({ accessTokenProvider: () => "should-not-be-used", fetchImpl });
    await expect(client.health()).resolves.toEqual({ status: "ok" });
    expect(new Headers(fetchImpl.mock.calls[0]?.[1]?.headers).has("Authorization")).toBe(false);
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
