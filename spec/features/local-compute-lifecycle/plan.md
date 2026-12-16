# Plan: local compute lifecycle

## Implementation

| Task | Agent | Dependencies | Story | Status |
|---|---|---|---|---|
| Record focused spec and ADR-0006 | `backend-dev` | Approved lifecycle decision | All | complete |
| Implement receipts, host admission, reconciliation, cancellation, persistence gating | `backend-dev` | Spec | US-001 through US-005 | complete |
| Add conditional metadata updates and execution fences | `backend-dev` | Spec | US-006 | complete |
| Wire pending identities, queue consumers, recovery timers, and follow-ons | `backend-dev` | Lifecycle and fences | US-007 | complete |
| Add deterministic lifecycle, backend-CAS, processor, and queue tests | `backend-dev` | Implementation | All | complete |
| Run targeted and broader relevant tests and formatting/lint | `backend-dev` | Tests | All | complete |
| Distinguish ambiguous acceptance from deterministic submission rejection across all workloads | `backend-dev` | Balanced review of #217 | US-002, US-005 through US-007 | complete |
| Reuse PostgreSQL connection settings for construction, CRUD, and conditional metadata writes | `backend-dev` | Balanced review of #217 | US-006 | complete |
| Integrate upstream optimized reads without losing conditional writes, scan boundaries or configured ports | `backend-dev` | Current main data-layer changes | US-006, US-007 | complete |
| Integrate current main's footprint tiling, prediction editing, imagery cap and bounded monitor history through fenced job state | `backend-dev` | Current main workflow changes | US-005 through US-007 | complete |
| Accept the upstream imagery download cap and footprint tile thread count in local receipts | `backend-dev` | Balanced review of #217 | US-001, US-005 | complete |
| Persist no-effect cancellation notices without re-saving the loaded model | `backend-dev` | Balanced review of #217 | US-004, US-006 | complete |
| Keep queue recovery scanning past a failing record, then report failures together | `backend-dev` | Balanced review of #217 | US-007 | complete |
| Read each metadata type once per queue recovery run | `backend-dev` | Balanced review of #217 | US-007 | complete |
| Report too-late Azure Batch cancellation so the provider outcome is kept | `backend-dev` | Balanced review of #218 | US-004 | complete |
| Close the pending execution record when a submission is definitely rejected | `backend-dev` | Balanced review of #217 | US-006, US-007 | complete |
| End an execution whose Batch task or job no longer exists | `backend-dev` | Cloud deployment review | US-004, US-006, US-007 | complete |
| Back off repeated processing failures, with one status line and no poison churn | `backend-dev` | Cloud deployment review | US-006, US-007 | complete |
| Leave records written before the upgrade to their own queue messages | `backend-dev` | Cloud deployment review | US-007 | complete |
| Ignore a runtime turn left for an execution an older build replaced | `backend-dev` | Cloud deployment review | US-006, US-007 | complete |
| Scan for lost queue messages every 5 minutes instead of every 30 seconds | `backend-dev` | Cloud deployment review | US-007 | complete |
| Register the local receipt timer only for local runs | `backend-dev` | Cloud deployment review | US-007 | complete |
| Fence uncertain Batch submissions and keep cancellation pending until the routed task is found | `backend-dev` | Max review of #217 | US-002, US-004, US-007 | complete |
| Preserve prediction edits, fresh retry identities, pending cleanup and durable footprint handoffs | `backend-dev` | Max review of #217 | US-005 through US-007 | complete |
| Recover orphaned local capacity reservations after a lost Docker response | `backend-dev` | Max review of #217 | US-003, US-004 | complete |
| Mark Batch submission at the task-add boundary and search fallback job IDs | `backend-dev` | Follow-up Max review of #217 | US-002, US-004, US-007 | complete |
| Retain accepted follow-on identities and safely hold ambiguous legacy handoffs | `backend-dev` | Follow-up Max review of #217 | US-006, US-007 | complete |
| Align local API and queue runners and recover reassigned reservation slots | `backend-dev` | Follow-up Max review of #217 | US-001 through US-004 | complete |
| Bound imagery AOI extraction memory with a windowed disk mask and streaming polygon selection | `backend-dev` | Full-scene OOM reproduction | US-003, US-005 | complete |

## Integration gates

| Task | Agent | Dependencies | Story | Status |
|---|---|---|---|---|
| Independently validate implementation against acceptance | `backend-validation` | Parent integration | All | pending parent |
| Validate disposable Docker execution and restart on a Docker-capable host | `backend-validation` | Approved local smoke environment | US-001 through US-005 | pending integration |
| Preserve lifecycle/fencing seams in progress and backend-neutral prerequisites | `backend-dev` | Parent-owned stack integration | All | pending parent |

This is the independent lifecycle prerequisite based on current main.
The backend-neutral/AML integration remains in the feature PR. No Azure
resources or compute configuration are changed by this prerequisite.

## Validation evidence

Rebased onto current main, the full core, API and queue suite passed
**1,292 tests** with four platform skips on Windows, with HTTP blocked. All
43 failures also fail on unchanged main there: 41 reach main's POSIX-only
`fcntl` lock or its Windows artifact-URL resolution, and two are the
request-guard API cases described below. Ten of main's Windows failures pass
here. Each replayed commit showed no new failures in the same comparison.

A verification-only plugin, applied identically to both trees, emulated
`fcntl` and resolved Windows artifact URLs. This branch then passed
**1,332 tests**; its three failures (both request-guard cases and one Windows
path-separator assertion) also fail on main. Main's other 35 failures there
come from its local merge replacing an open temporary file, which Windows
forbids; they pass here. New regressions cover PostgreSQL batch, list and
merge connection settings, local/Data Lake scan boundaries and metadata-type
prefix collisions. Local receipts must accept every processor's task
variables, and the tuning variables must reach the container. Review
follow-ups also cover persisted no-effect cancellation notices, queue
recovery past a failing record with one scan per metadata type,
too-late Azure Batch cancellation, and closing the pending execution record
when a submission is definitely rejected. The cloud deployment review adds
regressions for deleted Batch tasks and jobs, backoff of repeated failures,
records written before the upgrade, runtime state left by an older build,
and the queue timers' schedules and registration. Every commit from that
review passes the job-state, runner, data-layer and API suites with no new
failures. No
live service or compute job was used.

The #217 review follow-up passed **302 tests** with one Windows
symlink-privilege skip. The selector covered all runner/data-layer tests,
submission identity, job state/queue processing, imagery configuration/output
fallback, and queue handlers. It used the existing Python 3.11 interpreter
directly, with HTTP blocked and an explicit worktree `PYTHONPATH`; no Hatch,
installation, or environment synchronization ran.

Repository-pinned Black/isort/flake8 and compilation passed for the eight
changed Python files. AST comparisons confirmed unchanged progress/log
readers, imagery launch/output-pattern arguments, and PostgreSQL queries.
One preliminary run hit a Windows file-sharing `PermissionError` in the
unchanged claim-renewal test; its isolated rerun and the final selector passed.

After extracting the verified permission/output-pattern fixes, the
standalone main-based library and queue suite passed **625 tests** with
four platform skips and HTTP blocked. The known stale
`test_artifacts.py` call to removed `ArtifactProcessor.zip` remains excluded.
The five Linux permission tests also passed with real distinct producer and
consumer UIDs. No AML/neutral-only imports are present in this prerequisite.

The earlier development envelope passed 156 focused cases and 316 broader
regressions with two reproduced main API-guard failures deselected. The
complete earlier selector is retained below for those API boundaries.

```powershell
Set-Location .\hastelib
$env:PYTHONPATH = "$(Resolve-Path .\src);$(Resolve-Path ..)"
$tests = @(
    'tests\core\runners', 'tests\core\data_layer', 'tests\core\processors',
    'tests\core\utils\test_atomic_files.py',
    'tests\core\utils\test_batch_config.py',
    'tests\core\utils\test_validation_config.py',
    'tests\core\utils\test_errors.py',
    'tests\core\publishing\test_repository.py',
    'tests\core\publishing\test_lease.py',
    'tests\core\publishing\test_registry.py',
    '..\api\hastefuncqueues\tests',
    '..\api\hastefuncapi\tests\test_publishing_routes.py'
)
hatch run test:python -c "import pytest, sys; from unittest.mock import patch; block = patch('requests.sessions.Session.request', side_effect=AssertionError('Network disabled for unit validation')); block.start(); sys.exit(pytest.main(sys.argv[1:]))" @tests --ignore=tests\core\processors\test_artifacts.py -k 'not test_layer_request_rejects_workflow_owned_artifact_paths and not test_inference_launch_rejects_client_runtime_state' -q
hatch run test:python -m compileall -q src\hastegeo\core ..\api\hastefuncapi ..\api\hastefuncqueues
```

Both excluded API guard failures were reproduced against the original
`7243685` API source with HTTP disabled: `PutLayer` returns 500 instead of
400, and inference launch reaches a service call before rejecting supplied
runtime fields. Request-field guard work stays outside this prerequisite.

Black/isort (79 columns), blocking flake8, and compilation cover the changed
Python files. AST comparisons confirm that local file discovery and the
training log reader/metric/progress helpers remain unchanged for the progress
prerequisite. Run Hatch invocations sequentially because its conda provider
updates shared environment configuration.
