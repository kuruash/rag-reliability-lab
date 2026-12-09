import { useEffect, useRef, useState } from "react";
import type { RefObject } from "react";
import type { ApiClient } from "../api/client";
import type {
  DocumentResponse,
  DocumentUpdateResponse,
  DocumentUploadResponse,
  DocumentVersionResponse,
} from "../api/types";
import { authAwareErrorMessage } from "../auth/errors";
import { ErrorState, EmptyState, LoadingState } from "../components/AsyncState";
import { JobStatusPanel } from "../components/JobStatusPanel";
import { validatePdfFile } from "../utils/uploadValidation";

interface DocumentData {
  document: DocumentResponse;
  versions: DocumentVersionResponse[];
}

function errorMessage(caught: unknown, fallback: string): string {
  return authAwareErrorMessage(caught, fallback);
}

function UploadResult({ api, result }: { api: ApiClient; result: DocumentUploadResponse | DocumentUpdateResponse }) {
  return (
    <div className="success-box">
      <strong>Upload accepted for indexing.</strong>
      <dl className="details-grid compact-details">
        <div><dt>Document ID</dt><dd className="mono">{result.document_id}</dd></div>
        <div><dt>Version</dt><dd>{result.version}</dd></div>
        <div><dt>Job ID</dt><dd className="mono">{result.job_id}</dd></div>
        <div><dt>Initial status</dt><dd>{result.status}</dd></div>
      </dl>
      <JobStatusPanel api={api} jobId={result.job_id} />
    </div>
  );
}

export function DocumentsPage({ api }: { api: ApiClient }) {
  const [documentId, setDocumentId] = useState("");
  const [data, setData] = useState<DocumentData | null>(null);
  const [lookupLoading, setLookupLoading] = useState(false);
  const [lookupError, setLookupError] = useState<string | null>(null);
  const [versionsLoading, setVersionsLoading] = useState(false);
  const [versionsError, setVersionsError] = useState<string | null>(null);
  const [uploadResult, setUploadResult] = useState<DocumentUploadResponse | null>(null);
  const [replacementResult, setReplacementResult] = useState<DocumentUpdateResponse | null>(null);
  const [uploadError, setUploadError] = useState<string | null>(null);
  const [uploading, setUploading] = useState(false);
  const [uploadProgress, setUploadProgress] = useState<number | null>(null);
  const [confirmingDelete, setConfirmingDelete] = useState(false);
  const [deleteLoading, setDeleteLoading] = useState(false);
  const [deleteError, setDeleteError] = useState<string | null>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const replacementInputRef = useRef<HTMLInputElement>(null);
  const lookupControllerRef = useRef<AbortController | null>(null);
  const uploadControllerRef = useRef<AbortController | null>(null);
  const requestSequenceRef = useRef(0);

  useEffect(() => () => {
    lookupControllerRef.current?.abort();
    uploadControllerRef.current?.abort();
    lookupControllerRef.current = null;
    uploadControllerRef.current = null;
  }, []);

  async function loadDocument(id: string) {
    const requestSequence = ++requestSequenceRef.current;
    lookupControllerRef.current?.abort();
    const controller = new AbortController();
    lookupControllerRef.current = controller;
    setLookupLoading(true);
    setLookupError(null);
    setVersionsError(null);
    setVersionsLoading(true);
    try {
      const [documentResult, versionsResult] = await Promise.allSettled([
        api.getDocument(id, controller.signal),
        api.listDocumentVersions(id, { signal: controller.signal }),
      ]);
      if (controller.signal.aborted || requestSequence !== requestSequenceRef.current) return;
      if (documentResult.status === "rejected") {
        setData(null);
        setLookupError(errorMessage(documentResult.reason, "Document not found or unavailable."));
      } else {
        const versions = versionsResult.status === "fulfilled" ? versionsResult.value.items : [];
        setData({ document: documentResult.value, versions });
        if (versionsResult.status === "rejected") {
          setVersionsError(errorMessage(versionsResult.reason, "Unable to load version history."));
        }
      }
    } finally {
      if (requestSequence === requestSequenceRef.current) {
        setLookupLoading(false);
        setVersionsLoading(false);
      }
    }
  }

  async function chooseFile(file: File | undefined, mode: "upload" | "replace") {
    if (!file) return;
    uploadControllerRef.current?.abort();
    const controller = new AbortController();
    uploadControllerRef.current = controller;
    setUploadError(null);
    setUploadProgress(null);
    setUploading(true);
    try {
      const validationError = await validatePdfFile(file);
      if (controller.signal.aborted) return;
      if (validationError) {
        setUploadError(validationError);
        return;
      }
      if (mode === "upload") {
        const result = await api.uploadDocument(file, { onProgress: setUploadProgress, signal: controller.signal });
        if (controller.signal.aborted) return;
        setUploadResult(result);
        setReplacementResult(null);
        setDocumentId(result.document_id);
      } else if (data) {
        const result = await api.replaceDocument(data.document.document_id, file, { onProgress: setUploadProgress, signal: controller.signal });
        if (controller.signal.aborted) return;
        setReplacementResult(result);
        setUploadResult(null);
        await loadDocument(data.document.document_id);
      }
    } catch (caught) {
      if (controller.signal.aborted || (caught instanceof DOMException && caught.name === "AbortError")) return;
      setUploadError(errorMessage(caught, "Upload failed."));
    } finally {
      if (uploadControllerRef.current === controller) {
        uploadControllerRef.current = null;
        setUploading(false);
      }
    }
  }

  function cancelUpload() {
    uploadControllerRef.current?.abort();
    uploadControllerRef.current = null;
    setUploading(false);
  }

  async function confirmDelete() {
    if (!data) return;
    setDeleteLoading(true);
    setDeleteError(null);
    try {
      await api.deleteDocument(data.document.document_id);
      setData(null);
      setDocumentId("");
      setConfirmingDelete(false);
      setUploadResult(null);
      setReplacementResult(null);
    } catch (caught) {
      setDeleteError(errorMessage(caught, "Unable to delete document."));
    } finally {
      setDeleteLoading(false);
    }
  }

  return (
    <section>
      <div className="page-heading">
        <div><p className="eyebrow">Lifecycle state</p><h2>Documents</h2></div>
        <span className="muted">Known document IDs only; listing is not available.</span>
      </div>
      <div className="card">
        <h3>Upload a PDF</h3>
        <p className="muted">PDF files up to 10 MiB are accepted. Indexing happens asynchronously.</p>
        <input
          accept="application/pdf,.pdf"
          aria-label="PDF file"
          className="sr-only"
          onChange={(event) => { void chooseFile(event.target.files?.[0], "upload"); event.target.value = ""; }}
          ref={fileInputRef}
          type="file"
        />
        <button disabled={uploading} onClick={() => fileInputRef.current?.click()} type="button">
          {uploading ? "Uploading…" : "Choose PDF"}
        </button>
        {uploading && uploadProgress !== null && <progress aria-label="Upload progress" max="1" value={uploadProgress} />}
        {uploading && <button onClick={cancelUpload} type="button">Cancel upload</button>}
        {uploadError && <ErrorState message={uploadError} />}
        {uploadResult && <UploadResult api={api} result={uploadResult} />}
      </div>
      <div className="card">
        <h3>Find a document</h3>
        <form className="inline-form" onSubmit={(event) => { event.preventDefault(); if (documentId.trim()) void loadDocument(documentId.trim()); }}>
          <label className="sr-only" htmlFor="document-id">Document ID</label>
          <input id="document-id" onChange={(event) => setDocumentId(event.target.value)} placeholder="Document UUID" value={documentId} />
          <button disabled={!documentId.trim()} type="submit">{lookupLoading ? "Loading…" : "Look up"}</button>
        </form>
        {lookupError && <ErrorState message={lookupError} />}
        {!lookupLoading && !lookupError && !data && <EmptyState>Enter a document ID to inspect status, versions, or actions.</EmptyState>}
        {data && (
          <DocumentDetails
            api={api}
            data={data}
            deleteError={deleteError}
            confirmingDelete={confirmingDelete}
            deleteLoading={deleteLoading}
            onCancelDelete={() => setConfirmingDelete(false)}
            onCancelUpload={cancelUpload}
            onConfirmDelete={() => void confirmDelete()}
            onRequestDelete={() => { setDeleteError(null); setConfirmingDelete(true); }}
            onReplacement={(file) => void chooseFile(file, "replace")}
            replacementInputRef={replacementInputRef}
            replacementResult={replacementResult}
            uploadError={uploadError}
            uploading={uploading}
            uploadProgress={uploadProgress}
            versionsError={versionsError}
            versionsLoading={versionsLoading}
          />
        )}
      </div>
    </section>
  );
}

interface DocumentDetailsProps {
  api: ApiClient;
  data: DocumentData;
  deleteError: string | null;
  confirmingDelete: boolean;
  deleteLoading: boolean;
  onCancelDelete: () => void;
  onCancelUpload: () => void;
  onConfirmDelete: () => void;
  onRequestDelete: () => void;
  onReplacement: (file: File | undefined) => void;
  replacementInputRef: RefObject<HTMLInputElement | null>;
  replacementResult: DocumentUpdateResponse | null;
  uploadError: string | null;
  uploading: boolean;
  uploadProgress: number | null;
  versionsError: string | null;
  versionsLoading: boolean;
}

function DocumentDetails({
  api, data, confirmingDelete, deleteError, deleteLoading, onCancelDelete, onCancelUpload, onConfirmDelete,
  onRequestDelete, onReplacement, replacementInputRef, replacementResult, uploadError, uploading,
  uploadProgress, versionsError, versionsLoading,
}: DocumentDetailsProps) {
  const { document, versions } = data;
  return (
    <div className="document-details">
      <div className="details-header">
        <div><p className="eyebrow">Document detail</p><h3 className="mono">{document.document_id}</h3></div>
        <span className={`status status-${document.update_status}`}>{document.update_status.replace("_", " ")}</span>
      </div>
      <dl className="details-grid">
        <div><dt>Desired version</dt><dd>{document.desired_version}</dd></div>
        <div><dt>Active version</dt><dd>{document.active_version ?? "None published"}</dd></div>
        <div><dt>Indexing/publication</dt><dd>{document.active_version === document.desired_version ? "Published" : "Indexing or pending publication"}</dd></div>
      </dl>
      <div className="action-row">
        <input
          accept="application/pdf,.pdf"
          aria-label="Replacement PDF file"
          className="sr-only"
          onChange={(event) => { onReplacement(event.target.files?.[0]); event.target.value = ""; }}
          ref={replacementInputRef}
          type="file"
        />
        <button disabled={uploading} onClick={() => replacementInputRef.current?.click()} type="button">{uploading ? "Uploading replacement…" : "Upload replacement"}</button>
        <button className="danger-button" disabled={deleteLoading || confirmingDelete} onClick={onRequestDelete} type="button">Delete document</button>
      </div>
      {uploading && uploadProgress !== null && <progress aria-label="Replacement upload progress" max="1" value={uploadProgress} />}
      {uploading && <button onClick={onCancelUpload} type="button">Cancel upload</button>}
      {uploadError && <ErrorState message={uploadError} />}
      {replacementResult && <UploadResult api={api} result={replacementResult} />}
      {confirmingDelete && (
        <div className="confirmation" role="alertdialog" aria-label="Confirm document deletion">
          <p><strong>Delete this document?</strong> This revokes retrieval visibility and cannot be undone from the frontend.</p>
          <div className="action-row">
            <button className="danger-button" disabled={deleteLoading} onClick={onConfirmDelete} type="button">{deleteLoading ? "Deleting…" : "Confirm deletion"}</button>
            <button disabled={deleteLoading} onClick={onCancelDelete} type="button">Cancel</button>
          </div>
        </div>
      )}
      {deleteError && <ErrorState message={deleteError} />}
      <div className="versions">
        <h4>Version history</h4>
        {versionsLoading && <LoadingState label="Loading versions…" />}
        {versionsError && <ErrorState message={versionsError} />}
        {!versionsLoading && !versionsError && versions.length === 0 && <EmptyState>No versions are available.</EmptyState>}
        {versions.length > 0 && <div className="version-list">{versions.map((version) => (
          <div className="version-row" key={`${version.document_id}-${version.version}`}>
            <div><strong>Version {version.version}</strong><span className="muted">{version.status}</span></div>
            <span className={version.version === document.active_version ? "active-version" : "muted"}>
              {version.version === document.active_version ? "Active" : version.version === document.desired_version ? "Desired" : "Superseded or pending"}
            </span>
          </div>
        ))}</div>}
      </div>
    </div>
  );
}
