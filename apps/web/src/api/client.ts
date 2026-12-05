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

export interface UploadOptions {
  onProgress?: (progress: number) => void;
  signal?: AbortSignal;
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
