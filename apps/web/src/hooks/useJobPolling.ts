import { useEffect, useState } from "react";
import type { ApiClient } from "../api/client";
import type { JobResponse, JobStatus } from "../api/types";
import { authAwareErrorMessage } from "../auth/errors";

const TERMINAL_JOB_STATUSES: ReadonlySet<JobStatus> = new Set(["completed", "failed", "canceled"]);

export interface JobPollingState {
  job: JobResponse | null;
  loading: boolean;
  error: string | null;
}

export function useJobPolling(
  api: ApiClient,
  jobId: string | null,
  options: { initialIntervalMs?: number; maxIntervalMs?: number } = {},
): JobPollingState {
  const initialIntervalMs = options.initialIntervalMs ?? 1000;
  const maxIntervalMs = options.maxIntervalMs ?? 5000;
  const [state, setState] = useState<JobPollingState>({ job: null, loading: Boolean(jobId), error: null });

  useEffect(() => {
    if (!jobId) {
      setState({ job: null, loading: false, error: null });
      return;
    }
    const controller = new AbortController();
    let timeoutId: number | undefined;
    let intervalMs = initialIntervalMs;
    let active = true;

    setState({ job: null, loading: true, error: null });
    const poll = async () => {
      try {
        const job = await api.getJob(jobId, controller.signal);
        if (!active) return;
        setState({ job, loading: false, error: null });
        if (TERMINAL_JOB_STATUSES.has(job.status)) return;
        timeoutId = window.setTimeout(poll, intervalMs);
        intervalMs = Math.min(intervalMs * 2, maxIntervalMs);
      } catch (caught) {
        if (!active || controller.signal.aborted) return;
        setState({ job: null, loading: false, error: authAwareErrorMessage(caught, "Unable to load job status") });
      }
    };

    void poll();
    return () => {
      active = false;
      controller.abort();
      if (timeoutId !== undefined) window.clearTimeout(timeoutId);
    };
  }, [api, initialIntervalMs, jobId, maxIntervalMs]);

  return state;
}
