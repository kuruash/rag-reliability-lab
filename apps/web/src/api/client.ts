import type {
  ChatRequest,
  ChatResponse,
  DocumentListResponse,
  DocumentResponse,
  DocumentUpdateResponse,
  DocumentUploadResponse,
  DocumentVersionHistoryResponse,
  HealthResponse,
  JobResponse,
  SearchRequest,
  SearchResponse,
} from "./types";

export type AccessTokenProvider = () => string | null | Promise<string | null>;
export type FetchLike = typeof fetch;

export class ApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
    readonly detail?: unknown,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

export interface ApiClientOptions {
  baseUrl?: string;
  accessTokenProvider?: AccessTokenProvider;
  fetchImpl?: FetchLike;
}

export interface UploadOptions {
  onProgress?: (progress: number) => void;
  signal?: AbortSignal;
}

const defaultTokenProvider: AccessTokenProvider = () => null;

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null;
}

function isNullableString(value: unknown): value is string | null {
  return value === null || typeof value === "string";
}

const jobStatuses = new Set(["pending", "processing", "retry_pending", "completed", "failed", "canceled"]);

function parseDocumentListResponse(value: unknown): DocumentListResponse {
  if (!isRecord(value) || !Array.isArray(value.items) || !isNullableString(value.next_cursor)) {
    throw new ApiError("Invalid document list response", 0);
  }
  if (!value.items.every((item) => (
    isRecord(item)
    && typeof item.document_id === "string"
    && typeof item.name === "string"
    && Number.isInteger(item.desired_version)
    && (item.active_version === null || Number.isInteger(item.active_version))
    && ["current", "pending", "update_pending"].includes(String(item.update_status))
    && (item.indexing_status === null || jobStatuses.has(String(item.indexing_status)))
    && (item.job_id === null || typeof item.job_id === "string")
    && typeof item.created_at === "string"
    && typeof item.updated_at === "string"
  ))) {
    throw new ApiError("Invalid document list response", 0);
  }
  return value as unknown as DocumentListResponse;
}

function parseSearchResponse(value: unknown): SearchResponse {
  if (!isRecord(value) || !Array.isArray(value.evidence) || !isNullableString(value.reason)) {
    throw new ApiError("Invalid search response", 0);
  }
  const evidence = value.evidence;
  if (!evidence.every((item) => (
    isRecord(item)
    && typeof item.document_id === "string"
    && Number.isInteger(item.version)
    && Number.isInteger(item.page_number)
    && Number.isInteger(item.chunk_index)
    && typeof item.text === "string"
    && typeof item.score === "number"
    && Number.isFinite(item.score)
  ))) {
    throw new ApiError("Invalid search response", 0);
  }
  return value as unknown as SearchResponse;
}

function parseChatResponse(value: unknown): ChatResponse {
  if (!isRecord(value) || typeof value.answer !== "string" || !Array.isArray(value.citations)
    || !isNullableString(value.reason)
    || !["grounded", "insufficient_evidence", "abstained"].includes(String(value.status))) {
    throw new ApiError("Invalid chat response", 0);
  }
  if (!value.citations.every((citation) => (
    isRecord(citation)
    && typeof citation.citation_id === "string"
    && typeof citation.document_id === "string"
    && Number.isInteger(citation.version)
    && Number.isInteger(citation.page_number)
    && Number.isInteger(citation.chunk_index)
  ))) {
    throw new ApiError("Invalid chat response", 0);
  }
  return value as unknown as ChatResponse;
}

export class ApiClient {
  private readonly baseUrl: string;
  private readonly accessTokenProvider: AccessTokenProvider;
  private readonly fetchImpl: FetchLike;

  constructor(options: ApiClientOptions = {}) {
    this.baseUrl = (options.baseUrl ?? "").replace(/\/$/, "");
    this.accessTokenProvider = options.accessTokenProvider ?? defaultTokenProvider;
    this.fetchImpl = options.fetchImpl ?? fetch.bind(globalThis);
  }

  health(): Promise<HealthResponse> {
    return this.request<HealthResponse>("/health/live", { auth: false });
  }

  uploadDocument(file: File, options: UploadOptions = {}): Promise<DocumentUploadResponse> {
    const body = new FormData();
    body.append("file", file);
    if (options.onProgress) {
      return this.uploadWithProgress<DocumentUploadResponse>("/api/v1/documents", body, options);
    }
    return this.request<DocumentUploadResponse>("/api/v1/documents", {
      method: "POST",
      body,
      signal: options.signal,
    });
  }

  getDocument(documentId: string, signal?: AbortSignal): Promise<DocumentResponse> {
    return this.request<DocumentResponse>(`/api/v1/documents/${encodeURIComponent(documentId)}`, { signal });
  }

  async listDocuments(
    options: { limit?: number; cursor?: string; signal?: AbortSignal } = {},
  ): Promise<DocumentListResponse> {
    const query = new URLSearchParams();
    if (options.limit !== undefined) query.set("limit", String(options.limit));
    if (options.cursor !== undefined) query.set("cursor", options.cursor);
    const suffix = query.toString() ? `?${query.toString()}` : "";
    const response = await this.request<unknown>(`/api/v1/documents${suffix}`, { signal: options.signal });
    return parseDocumentListResponse(response);
  }

  replaceDocument(
    documentId: string,
    file: File,
    options: UploadOptions = {},
  ): Promise<DocumentUpdateResponse> {
    const body = new FormData();
    body.append("file", file);
    const path = `/api/v1/documents/${encodeURIComponent(documentId)}`;
    if (options.onProgress) {
      return this.uploadWithProgress<DocumentUpdateResponse>(path, body, {
        ...options,
        method: "PUT",
      });
    }
    return this.request<DocumentUpdateResponse>(
      path,
      { method: "PUT", body, signal: options.signal },
    );
  }

  listDocumentVersions(
    documentId: string,
    options: { limit?: number; offset?: number; signal?: AbortSignal } = {},
  ): Promise<DocumentVersionHistoryResponse> {
    const query = new URLSearchParams();
    if (options.limit !== undefined) query.set("limit", String(options.limit));
    if (options.offset !== undefined) query.set("offset", String(options.offset));
    const suffix = query.toString() ? `?${query.toString()}` : "";
    return this.request<DocumentVersionHistoryResponse>(
      `/api/v1/documents/${encodeURIComponent(documentId)}/versions${suffix}`,
      { signal: options.signal },
    );
  }

  getJob(jobId: string, signal?: AbortSignal): Promise<JobResponse> {
    return this.request<JobResponse>(`/api/v1/jobs/${encodeURIComponent(jobId)}`, { signal });
  }

  async search(payload: SearchRequest, signal?: AbortSignal): Promise<SearchResponse> {
    const response = await this.request<unknown>("/api/v1/search", {
      method: "POST",
      json: payload,
      signal,
    });
    return parseSearchResponse(response);
  }

  async chat(payload: ChatRequest, signal?: AbortSignal): Promise<ChatResponse> {
    const response = await this.request<unknown>("/api/v1/chat", {
      method: "POST",
      json: payload,
      signal,
    });
    return parseChatResponse(response);
  }

  async deleteDocument(documentId: string): Promise<void> {
    await this.request<void>(`/api/v1/documents/${encodeURIComponent(documentId)}`, {
      method: "DELETE",
    });
  }

  private async request<T>(
    path: string,
    options: {
      method?: string;
      body?: BodyInit;
      json?: unknown;
      auth?: boolean;
      signal?: AbortSignal;
    } = {},
  ): Promise<T> {
    const headers = new Headers();
    let body = options.body;
    if (options.json !== undefined) {
      headers.set("Content-Type", "application/json");
      body = JSON.stringify(options.json);
    }
    if (options.auth !== false) {
      const token = await this.accessTokenProvider();
      if (token) headers.set("Authorization", `Bearer ${token}`);
    }

    const response = await this.fetchImpl(`${this.baseUrl}${path}`, {
      method: options.method ?? "GET",
      headers,
      body,
      signal: options.signal,
    });
    if (!response.ok) {
      let detail: unknown;
      try {
        detail = await response.json();
      } catch {
        detail = undefined;
      }
      const message = typeof detail === "object" && detail !== null && "detail" in detail
        ? String(detail.detail)
        : `Request failed with status ${response.status}`;
      throw new ApiError(message, response.status, detail);
    }
    if (response.status === 204) return undefined as T;
    return response.json() as Promise<T>;
  }

  private async uploadWithProgress<T>(
    path: string,
    body: FormData,
    options: UploadOptions & { method?: string },
  ): Promise<T> {
    const token = await this.accessTokenProvider();
    return new Promise<T>((resolve, reject) => {
      const request = new XMLHttpRequest();
      let settled = false;
      const abort = () => {
        request.abort();
        finish(() => reject(new DOMException("The upload was canceled", "AbortError")));
      };
      const finish = (callback: () => void) => {
        if (settled) return;
        settled = true;
        options.signal?.removeEventListener("abort", abort);
        callback();
      };

      request.open(options.method ?? "POST", `${this.baseUrl}${path}`);
      if (token) request.setRequestHeader("Authorization", `Bearer ${token}`);
      request.responseType = "json";
      request.upload.onprogress = (event) => {
        if (event.lengthComputable) options.onProgress?.(event.loaded / event.total);
      };
      request.onload = () => {
        const detail = request.response;
        if (request.status >= 200 && request.status < 300) {
          finish(() => resolve(detail as T));
          return;
        }
        const message = typeof detail === "object" && detail !== null && "detail" in detail
          ? String(detail.detail)
          : `Request failed with status ${request.status}`;
        finish(() => reject(new ApiError(message, request.status, detail)));
      };
      request.onerror = () => finish(() => reject(new ApiError("Network request failed", 0)));
      request.onabort = () => finish(() => reject(new DOMException("The upload was canceled", "AbortError")));
      if (options.signal?.aborted) {
        abort();
        return;
      }
      options.signal?.addEventListener("abort", abort, { once: true });
      request.send(body);
    });
  }
}
