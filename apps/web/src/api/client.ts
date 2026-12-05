import type {
  ChatRequest,
  ChatResponse,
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

const defaultTokenProvider: AccessTokenProvider = () => null;

export class ApiClient {
  private readonly baseUrl: string;
  private readonly accessTokenProvider: AccessTokenProvider;
  private readonly fetchImpl: FetchLike;

  constructor(options: ApiClientOptions = {}) {
    this.baseUrl = (options.baseUrl ?? "").replace(/\/$/, "");
    this.accessTokenProvider = options.accessTokenProvider ?? defaultTokenProvider;
    this.fetchImpl = options.fetchImpl ?? fetch;
  }

  health(): Promise<HealthResponse> {
    return this.request<HealthResponse>("/health/live", { auth: false });
  }

  uploadDocument(file: File): Promise<DocumentUploadResponse> {
    const body = new FormData();
    body.append("file", file);
    return this.request<DocumentUploadResponse>("/api/v1/documents", {
      method: "POST",
      body,
    });
  }

  getDocument(documentId: string): Promise<DocumentResponse> {
    return this.request<DocumentResponse>(`/api/v1/documents/${encodeURIComponent(documentId)}`);
  }

  replaceDocument(documentId: string, file: File): Promise<DocumentUpdateResponse> {
    const body = new FormData();
    body.append("file", file);
    return this.request<DocumentUpdateResponse>(
      `/api/v1/documents/${encodeURIComponent(documentId)}`,
      { method: "PUT", body },
    );
  }

  listDocumentVersions(
    documentId: string,
    options: { limit?: number; offset?: number } = {},
  ): Promise<DocumentVersionHistoryResponse> {
    const query = new URLSearchParams();
    if (options.limit !== undefined) query.set("limit", String(options.limit));
    if (options.offset !== undefined) query.set("offset", String(options.offset));
    const suffix = query.toString() ? `?${query.toString()}` : "";
    return this.request<DocumentVersionHistoryResponse>(
      `/api/v1/documents/${encodeURIComponent(documentId)}/versions${suffix}`,
    );
  }

  getJob(jobId: string): Promise<JobResponse> {
    return this.request<JobResponse>(`/api/v1/jobs/${encodeURIComponent(jobId)}`);
  }

  search(payload: SearchRequest): Promise<SearchResponse> {
    return this.request<SearchResponse>("/api/v1/search", {
      method: "POST",
      json: payload,
    });
  }

  chat(payload: ChatRequest): Promise<ChatResponse> {
    return this.request<ChatResponse>("/api/v1/chat", {
      method: "POST",
      json: payload,
    });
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
}
