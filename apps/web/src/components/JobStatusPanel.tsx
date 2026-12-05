import type { ApiClient } from "../api/client";
import { useJobPolling } from "../hooks/useJobPolling";
import { ErrorState, LoadingState } from "./AsyncState";

const labels = {
  pending: "Pending",
  processing: "Processing",
  retry_pending: "Waiting to retry",
  completed: "Completed",
  failed: "Failed",
  canceled: "Canceled",
} as const;

export function JobStatusPanel({ api, jobId }: { api: ApiClient; jobId: string }) {
  const { job, loading, error } = useJobPolling(api, jobId);
  return (
    <div className="job-panel" aria-live="polite">
      <div className="job-heading"><h4>Indexing job</h4><span className="mono">{jobId}</span></div>
      {loading && <LoadingState label="Checking indexing status…" />}
      {error && <ErrorState message={error} />}
      {job && <>
        <p className={`status status-${job.status}`}>{labels[job.status]}</p>
        <dl className="job-details">
          <div><dt>Version</dt><dd>{job.version}</dd></div>
          <div><dt>Attempts</dt><dd>{job.attempts}</dd></div>
        </dl>
        {job.last_error && <p className="error-state">{job.last_error}</p>}
      </>}
    </div>
  );
}
