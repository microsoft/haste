export function activeJobIndicatorProps(indicator) {
  return {
    ...indicator,
    currentStep: indicator.currentStep ?? undefined,
    totalSteps: indicator.totalSteps ?? undefined,
    progressPct: indicator.progressPct ?? undefined,
  };
}

export const ACTIVE_JOBS_ENDPOINT = "GetActiveJobs";

export function activeJobsHeaders(etag) {
  const headers = {};
  if (etag) headers["If-None-Match"] = etag;
  return headers;
}

export function shouldPollActiveJobs({ visibilityState, requestRunning }) {
  return visibilityState === "visible" && !requestRunning;
}

export function activeJobsAfterResponse(currentJobs, { data, status }) {
  return status === 304 ? currentJobs : data?.jobs || [];
}

export function activeJobsAnnouncement(previousJobs, nextJobs) {
  if (previousJobs === null) return "";
  const previous = new Set(previousJobs.map(job => job.key));
  const next = new Set(nextJobs.map(job => job.key));
  const added = nextJobs.filter(job => !previous.has(job.key));
  const removed = previousJobs.filter(job => !next.has(job.key));
  const names = jobs => jobs.map(job => job.name || job.kind || "Job").join(", ");
  return [
    added.length ? `New active jobs: ${names(added)}.` : "",
    removed.length
      ? `Jobs no longer listed as active: ${names(removed)}. Check the project for the final outcome.`
      : "",
  ].filter(Boolean).join(" ");
}
