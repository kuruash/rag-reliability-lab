export type UUID = string;

export interface HealthResponse {
  status: string;
}

export interface DocumentUploadResponse {
  document_id: UUID;
  version: number;
  status: "pending";
  job_id: UUID;
}

export interface DocumentUpdateResponse {
  document_id: UUID;
  version: number;
  status: string;
  job_id: UUID;
  object_key: string;
  sha256: string;
  created_at: string;
  updated_at: string;
}

export interface DocumentResponse {
  document_id: UUID;
  desired_version: number;
  active_version: number | null;
  deleted_at: string | null;
  update_status: "current" | "pending" | "update_pending" | "deleted";
}

export interface DocumentListItemResponse {
  document_id: UUID;
  name: string;
  desired_version: number;
  active_version: number | null;
  update_status: "current" | "pending" | "update_pending";
  indexing_status: JobStatus | null;
  job_id: UUID | null;
  created_at: string;
  updated_at: string;
}

export interface DocumentListResponse {
  items: DocumentListItemResponse[];
  next_cursor: string | null;
}

export interface DocumentVersionResponse {
  document_id: UUID;
  version: number;
  status: string;
  object_key: string;
  sha256: string;
  created_at: string;
  updated_at: string;
}

export interface DocumentVersionHistoryResponse {
  document_id: UUID;
  items: DocumentVersionResponse[];
  total: number;
  limit: number;
  offset: number;
}

export type JobStatus = "pending" | "processing" | "retry_pending" | "completed" | "failed" | "canceled";

export interface JobResponse {
  job_id: UUID;
  document_id: UUID;
  version: number;
  status: JobStatus;
  attempts: number;
  last_error: string | null;
  next_attempt_at: string | null;
  started_at: string | null;
  completed_at: string | null;
  failed_at: string | null;
  canceled_at: string | null;
  created_at: string;
  updated_at: string;
}

export interface SearchEvidenceResponse {
  document_id: UUID;
  version: number;
  page_number: number;
  chunk_index: number;
  text: string;
  score: number;
}

export interface SearchResponse {
  evidence: SearchEvidenceResponse[];
  reason: string | null;
}

export interface ChatCitationResponse {
  citation_id: string;
  document_id: UUID;
  version: number;
  page_number: number;
  chunk_index: number;
}

export type ChatStatus = "grounded" | "insufficient_evidence" | "abstained";

export interface ChatResponse {
  answer: string;
  citations: ChatCitationResponse[];
  status: ChatStatus;
  reason: string | null;
}

export interface SearchRequest {
  query: string;
  top_k?: number;
}

export interface ChatRequest {
  question: string;
  top_k?: number;
}
