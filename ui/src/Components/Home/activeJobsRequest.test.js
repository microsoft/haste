import { activeJobIndicatorProps } from "./activeJobsRequest.js";

test("missing progress uses the legacy status fallback without erasing zero", () => {
  assert.equal(activeJobIndicatorProps({ currentStep: null }).currentStep, undefined);
  assert.equal(activeJobIndicatorProps({ currentStep: 0 }).currentStep, 0);
  assert.equal(activeJobIndicatorProps({ status: "Queued" }).status, "Queued");
});
import assert from "node:assert/strict";
import test from "node:test";

import {
  ACTIVE_JOBS_ENDPOINT,
  activeJobsAfterResponse,
  activeJobsAnnouncement,
  activeJobsHeaders,
  shouldPollActiveJobs,
} from "./activeJobsRequest.js";

test("uses one stable Active Jobs endpoint", () => {
  assert.equal(ACTIVE_JOBS_ENDPOINT, "GetActiveJobs");
});

test("retains current jobs after an unchanged response", () => {
  const current = [{ key: "job-1" }];

  assert.equal(
    activeJobsAfterResponse(current, { data: null, status: 304 }),
    current
  );
  assert.deepEqual(
    activeJobsAfterResponse(current, {
      data: { jobs: [{ key: "job-2" }] },
      status: 200,
    }),
    [{ key: "job-2" }]
  );
});

test("omits the conditional header before the first response", () => {
  assert.deepEqual(activeJobsHeaders(null), {});
});

test("adds a conditional header when available", () => {
  assert.deepEqual(activeJobsHeaders('"etag"'), {
    "If-None-Match": '"etag"',
  });
});

test("polls only while visible and idle", () => {
  assert.equal(
    shouldPollActiveJobs({
      visibilityState: "visible",
      requestRunning: false,
    }),
    true
  );
  assert.equal(
    shouldPollActiveJobs({
      visibilityState: "hidden",
      requestRunning: false,
    }),
    false
  );
  assert.equal(
    shouldPollActiveJobs({
      visibilityState: "visible",
      requestRunning: true,
    }),
    false
  );
});

test("announces arrivals and departures without inventing terminal outcomes", () => {
  const previous = [{ key: "old", name: "Training" }];
  const next = [{ key: "new", name: "Embedding" }];
  assert.equal(
    activeJobsAnnouncement(previous, next),
    "New active jobs: Embedding. Jobs no longer listed as active: Training. Check the project for the final outcome."
  );
  assert.equal(
    activeJobsAnnouncement(next, []),
    "Jobs no longer listed as active: Embedding. Check the project for the final outcome."
  );
});

test("initial hydration and progress-only polls do not announce list changes", () => {
  const jobs = [{ key: "one", name: "Training", progressPct: 20 }];
  assert.equal(activeJobsAnnouncement(null, jobs), "");
  assert.equal(
    activeJobsAnnouncement(jobs, [{ ...jobs[0], progressPct: 40 }]),
    ""
  );
  assert.equal(activeJobsAnnouncement([], jobs), "New active jobs: Training.");
});
