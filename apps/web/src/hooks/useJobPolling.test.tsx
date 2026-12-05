import { render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { ApiClient } from "../api/client";
import type { JobResponse } from "../api/types";
import { useJobPolling } from "./useJobPolling";

const baseJob: JobResponse = {
  job_id: "job-1", document_id: "document-1", version: 1, status: "pending", attempts: 0,
  last_error: null, next_attempt_at: null, started_at: null, completed_at: null,
  failed_at: null, canceled_at: null, created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z",
};

function Harness({ api }: { api: ApiClient }) {
  const state = useJobPolling(api, "job-1", { initialIntervalMs: 10, maxIntervalMs: 20 });
  return <output>{state.error ?? state.job?.status ?? (state.loading ? "loading" : "empty")}</output>;
}

describe("useJobPolling", () => {
  it("polls running states and stops on a terminal state", async () => {
    const getJob = vi.fn()
      .mockResolvedValueOnce({ ...baseJob, status: "pending" })
      .mockResolvedValueOnce({ ...baseJob, status: "processing" })
      .mockResolvedValueOnce({ ...baseJob, status: "completed", completed_at: "2026-01-01T00:00:01Z" });
    const api = { getJob } as unknown as ApiClient;
    render(<Harness api={api} />);
    await waitFor(() => expect(getJob).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(getJob).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(screen.getByText("completed")).toBeInTheDocument());
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(getJob).toHaveBeenCalledTimes(3);
  });

  it("aborts the active request when unmounted", async () => {
    let requestSignal: AbortSignal | undefined;
    const getJob = vi.fn((_jobId: string, signal?: AbortSignal) => {
      requestSignal = signal;
      return new Promise<JobResponse>(() => undefined);
    });
    const api = { getJob } as unknown as ApiClient;
    const view = render(<Harness api={api} />);
    await waitFor(() => expect(getJob).toHaveBeenCalledTimes(1));
    view.unmount();
    expect(requestSignal?.aborted).toBe(true);
  });
});
