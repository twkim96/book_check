import { useEffect, useRef } from "react";

import { ApiError, api } from "./api";
import type { JobRecord } from "./types";

export const ACTIVE_JOB_STATES = ["queued", "validating", "running", "verifying"];
export const TERMINAL_JOB_STATES = ["succeeded", "failed", "needs_review", "interrupted", "cancelled"];

const POLL_MS = 1_500;
const RETRY_MS = 3_000;

/**
 * What a finished mutation job means for the screen that queued it.
 * - applied: the change is in place.
 * - applied_with_review: the change is in place but a post-check (index
 *   refresh, Doctor) needs attention; the screen must still reload.
 * - not_applied: failed, interrupted, cancelled, or the plan went stale at
 *   its turn (reconfirmation_required) and nothing was changed.
 */
export type JobOutcome = "applied" | "applied_with_review" | "not_applied";

export function jobOutcome(record: JobRecord): JobOutcome {
  if (record.state === "succeeded") return "applied";
  if (record.state === "needs_review" && record.error?.code !== "reconfirmation_required") {
    return "applied_with_review";
  }
  return "not_applied";
}

/** One line for an outcome other than a clean success. */
export function jobOutcomeMessage(record: JobRecord, label: string): string {
  if (jobOutcome(record) === "applied_with_review") {
    return `${label} 작업은 적용됐지만 재확인이 필요합니다: ${record.message || "작업 이력을 확인하세요."}`;
  }
  if (record.state === "cancelled") return `대기 중인 ${label} 작업을 취소했습니다.`;
  if (record.error?.code === "reconfirmation_required") {
    return `${label} 작업을 실행하지 않았습니다. 실행 차례에 상태가 바뀌어 다시 확인해야 합니다: ${record.error.message}`;
  }
  return record.error?.message ?? `${label} 작업이 완료되지 않았습니다. 작업 이력을 확인하세요.`;
}

/**
 * Follow a queued job until it ends. `finished` gets the terminal record;
 * `lost` is called once if the job can no longer be read (4xx). Server or
 * network errors are retried. Polling pauses while the tab is hidden.
 */
export function useJobOutcome(
  jobId: string | undefined,
  finished: (record: JobRecord) => void,
  lost?: (message: string) => void,
) {
  // Keep the latest callbacks: filters or pages may change while the job runs.
  const finishedRef = useRef(finished);
  const lostRef = useRef(lost);
  finishedRef.current = finished;
  lostRef.current = lost;
  useEffect(() => {
    if (!jobId) return;
    let cancelled = false;
    let timer: number | undefined;
    const schedule = (delay: number) => { timer = window.setTimeout(poll, delay); };
    const poll = async () => {
      if (document.hidden) { schedule(POLL_MS); return; }
      try {
        const record = await api<JobRecord>(`/api/jobs/${jobId}`);
        if (cancelled) return;
        if (TERMINAL_JOB_STATES.includes(record.state)) { finishedRef.current(record); return; }
        schedule(POLL_MS);
      } catch (reason) {
        if (cancelled) return;
        // A missing or forbidden job will not appear later: stop polling.
        if (reason instanceof ApiError && reason.status >= 400 && reason.status < 500) {
          lostRef.current?.(reason.message || "작업 상태를 확인하지 못했습니다.");
          return;
        }
        schedule(RETRY_MS);
      }
    };
    void poll();
    return () => { cancelled = true; window.clearTimeout(timer); };
  }, [jobId]);
}
