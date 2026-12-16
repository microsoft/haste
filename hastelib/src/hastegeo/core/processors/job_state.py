# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License.

import time
from dataclasses import dataclass
from enum import Enum
from threading import Event, Thread
from typing import Callable

from pydantic import BaseModel, Field

from ..config import Config
from ..data_layer.conditional import JsonDocument
from ..models.projects import (
    ImageLayer,
    ImageryPreprocessJob,
    InferenceJob,
    Model,
    ModelArtifacts,
    TrainingJob,
    ZipJob,
)
from ..utils.logs import Logger
from ..utils.metadata import MetadataUtils
from ..utils.queues import AzureQueueHandler
from .footprint_tiles import FOOTPRINT_TILE_FIELDS
from .metadata import MetadataProcessor

JobRecord = ImageLayer | Model | ModelArtifacts
RUNTIME_KEY = "_jobRuntime"
LEGACY_HANDOFFS_KEY = "_legacyHandoffs"
# Fields another workflow owns; job submissions never restore their snapshot.
FOREIGN_FIELDS = {
    "IMAGELAYER": frozenset(FOOTPRINT_TILE_FIELDS),
    "MODEL": frozenset({"editedPredictions"}),
}
# A failing turn is retried after 30 s, doubling up to an hour; each retry
# replaces the previous interruption line rather than adding one.
RETRY_DELAY_SECONDS = 30
MAX_RETRY_DELAY_SECONDS = 3600
INTERRUPTED_PREFIX = "Job processing interrupted"


class Workload(str, Enum):
    IMAGERY = "imagery"
    TRAINING = "training"
    INFERENCE = "inference"
    EMBEDDING = "embedding"
    ZIP = "zip"


@dataclass(frozen=True)
class Workflow:
    model: type[ImageLayer] | type[Model] | type[ModelArtifacts]
    metadata_type: str
    key: str
    status: str
    message: str
    job: str
    queue: str
    batch_job: str
    prefix: str
    fields: frozenset[str]
    current_task: str | None = None
    # Published results: merged on commit, never copied from submissions.
    outputs: frozenset[str] = frozenset()


PROGRESS_FIELDS = {
    "status",
    "statusMessage",
    "currentStep",
    "totalSteps",
    "progressPct",
}
WORKFLOWS = {
    Workload.IMAGERY: Workflow(
        ImageLayer,
        "IMAGELAYER",
        "imageLayerId",
        "status",
        "statusMessage",
        "preprocessJob",
        "image_queue_name",
        "imageryprep_batch_job_id",
        "img",
        frozenset(
            PROGRESS_FIELDS
            | {
                "preprocessJob",
                "imageryPath",
                "preEventPreviewUrls",
                "preEventMosaicCogImageryUrl",
                "preEventProcessedImageryUrl",
                "postEventPreviewUrls",
                "postEventMosaicCogImageryUrl",
                "postEventProcessedImageryUrl",
                "processedImageryUrls",
                "rawImageryUrls",
                "previewSourceImageryUrls",
                "normalizationMeans",
                "normalizationStds",
                "buildingFootprintsUrl",
                "validAreaMaskUrl",
                "labelProjectId",
                "labelsUrl",
            }
        ),
    ),
    Workload.TRAINING: Workflow(
        Model,
        "MODEL",
        "modelId",
        "status",
        "statusMessage",
        "trainingJob",
        "train_queue_name",
        "training_batch_job_id",
        "trn",
        frozenset(
            PROGRESS_FIELDS
            | {
                "trainingJob",
                "trainDate",
                "checkpointPath",
                "trainingOutputPath",
                "labelsUrl",
            }
        ),
    ),
    Workload.INFERENCE: Workflow(
        Model,
        "MODEL",
        "modelId",
        "inferenceStatus",
        "inferenceStatusMessage",
        "inferenceJobs",
        "inference_queue_name",
        "inference_batch_job_id",
        "inf",
        frozenset(
            {
                "inferenceJobs",
                "currentInferenceTaskId",
                "inferenceStatus",
                "inferenceStatusMessage",
                "inferenceCurrentStep",
                "inferenceTotalSteps",
                "inferenceProgressPct",
                "inferenceOutputPath",
                "predictionGpkgFilename",
            }
        ),
        "currentInferenceTaskId",
        frozenset(
            {
                "predictedDamageLayerUrl",
                "gpkgUrl",
                "predictionAttrsUrl",
                "predictionRevision",
                "predictedBuildingCount",
                "predictedAt",
            }
        ),
    ),
    Workload.EMBEDDING: Workflow(
        Model,
        "MODEL",
        "modelId",
        "status",
        "statusMessage",
        "embeddingJob",
        "embedding_queue_name",
        "training_batch_job_id",
        "emb",
        frozenset(
            PROGRESS_FIELDS
            | {
                "embeddingJob",
                "embeddingsGeoJSONUrl",
                "pmtilesUrl",
                "featuresSidecarUrl",
            }
        ),
    ),
    Workload.ZIP: Workflow(
        ModelArtifacts,
        "MODEL_ARTIFACTS",
        "modelId",
        "zipStatus",
        "zipStatusMessage",
        "zipJobs",
        "zip_queue_name",
        "artifact_batch_job_id",
        "zip",
        frozenset(
            {
                "zipJobs",
                "currentZipJobUid",
                "zipStatus",
                "zipStatusMessage",
                "zipUrl",
                "trainingZipUrl",
                "trainingZipSize",
                "inferenceZipUrl",
                "inferenceZipSize",
            }
        ),
        "currentZipJobUid",
    ),
}


class TaskIdentity(BaseModel):
    job_id: str
    task_id: str


class RuntimeTurn(BaseModel):
    attempt: str
    backend: str
    revision: int = 0
    claim: str | None = None
    lease_until: float = 0
    next_poll: float = 0
    request_id: str | None = None
    handled_request_ids: list[str] = Field(default_factory=list)
    error: str | None = None
    # Consecutive failed turns; sets the retry backoff, reset by progress.
    failures: int = 0
    submission_pending: bool = False
    cleanup: list[TaskIdentity] = Field(default_factory=list)
    actions: dict[str, str] = Field(default_factory=dict)


def current_job(data: dict, workload: Workload) -> dict:
    workflow = WORKFLOWS[workload]
    if workflow.current_task:
        task_id = data.get(workflow.current_task)
        if not task_id:
            return {}
        return next(
            (
                job
                for job in (data.get(workflow.job) or [])
                if job.get("taskId") == task_id
            ),
            {},
        )
    return data.get(workflow.job) or {}


def attempt_id(data: dict, workload: Workload) -> str | None:
    return current_job(data, workload).get("taskId")


def has_runtime(data: dict, workload: Workload) -> bool:
    """Whether the job-state pipeline has written this workload's turn.

    Records written before it have none; only their own queue messages
    drive them, as before.
    """
    runtime = data.get(RUNTIME_KEY)
    return isinstance(runtime, dict) and bool(runtime.get(workload.value))


def clear_current_identity(data: dict, workload: Workload) -> None:
    workflow = WORKFLOWS[workload]
    if workflow.current_task:
        data[workflow.current_task] = None
    else:
        data[workflow.job] = None


def ensure_pending_identity(
    data: dict, workload: Workload, config: Config
) -> None:
    workflow = WORKFLOWS[workload]
    existing = current_job(data, workload)
    if existing.get("jobId") and existing.get("taskId"):
        return
    values = {
        "jobId": existing.get("jobId")
        or config.get_azure_batch_config()[workflow.batch_job][:64],
        "taskId": existing.get("taskId")
        or f"{workflow.prefix}-{MetadataUtils.generate_id()}",
        "projectId": data["projectId"],
        "status": config.get_status_types().PENDING.value,
        "creationDate": MetadataUtils.get_timestamp(),
    }
    if workload == Workload.IMAGERY:
        job = ImageryPreprocessJob(imageLayerId=data["imageLayerId"], **values)
    elif workload == Workload.INFERENCE:
        job = InferenceJob(modelId=data["modelId"], **values)
    elif workload == Workload.ZIP:
        job = ZipJob(
            modelId=data["modelId"],
            imageLayerId=data.get("imageLayerId"),
            **values,
        )
    else:
        job = TrainingJob(modelId=data["modelId"], **values)
    if workflow.current_task:
        jobs = data.get(workflow.job) or []
        data[workflow.job] = [
            item for item in jobs if item.get("taskId") != job.taskId
        ] + [job.model_dump(mode="json")]
        data[workflow.current_task] = job.taskId
    else:
        data[workflow.job] = job.model_dump(mode="json")


class JobStateRepository:
    """Atomic, current-attempt runtime updates shared by queue consumers."""

    def __init__(
        self,
        config: Config,
        processor_factory: Callable[
            ..., MetadataProcessor
        ] = MetadataProcessor,
        clock: Callable[[], float] = time.time,
        claim_seconds: float = 300,
        renewal_interval_seconds: float = 60,
    ) -> None:
        self.config = config
        self.processor_factory = processor_factory
        self.clock = clock
        self.claim_seconds = claim_seconds
        self.renewal_interval_seconds = renewal_interval_seconds
        self.logger = Logger.get_logger(__name__)
        self.statuses = config.get_status_types()

    def processor(
        self, workload: Workload, project_id: str | None
    ) -> MetadataProcessor:
        workflow = WORKFLOWS[workload]
        return self.processor_factory(
            data_type=getattr(
                self.config.get_metadata_types(), workflow.metadata_type
            ).value,
            partition_key=project_id,
            config=self.config,
        )

    def _identity(self, data: dict, workload: Workload) -> tuple[str, str]:
        project_id, record_id = data.get("projectId"), data.get(
            WORKFLOWS[workload].key
        )
        if not all(
            isinstance(value, str)
            and value
            and all(char.isalnum() or char in "-_." for char in value)
            and value not in {".", ".."}
            for value in (project_id, record_id)
        ):
            raise ValueError(
                "Job messages require valid project and record identifiers"
            )
        return project_id, record_id

    def turn(self, data: dict, workload: Workload) -> RuntimeTurn:
        raw = data.get(RUNTIME_KEY, {}).get(workload.value)
        attempt = attempt_id(data, workload)
        job = current_job(data, workload)
        legacy_pending = (
            self.config.runner_type == "azure_batch"
            and data.get(WORKFLOWS[workload].status)
            in {self.statuses.PENDING.value, self.statuses.CANCELLED.value}
            and job.get("status") == self.statuses.PENDING.value
            and bool(job.get("jobId") and job.get("taskId"))
        )
        if raw:
            stored = RuntimeTurn.model_validate(raw)
            if not attempt or stored.attempt == attempt:
                if "submission_pending" not in raw:
                    stored.submission_pending = legacy_pending
                return stored
            # An older build started this execution and kept the turn of the
            # one it replaced. That turn's claim, backoff and follow-ons are
            # stale; only the cleanup it still owes carries over.
            return RuntimeTurn(
                attempt=attempt,
                backend=self.config.runner_type,
                cleanup=stored.cleanup,
                submission_pending=legacy_pending,
                handled_request_ids=list(
                    dict.fromkeys(
                        stored.handled_request_ids
                        + ([stored.request_id] if stored.request_id else [])
                    )
                ),
            )
        if not attempt:
            raise ValueError("Job record has no pending execution identity")
        return RuntimeTurn(
            attempt=attempt,
            backend=self.config.runner_type,
            submission_pending=legacy_pending,
        )

    @staticmethod
    def _set_turn(data: dict, workload: Workload, turn: RuntimeTurn) -> None:
        data.setdefault(RUNTIME_KEY, {})[workload.value] = turn.model_dump(
            mode="json"
        )

    def needs_processing(self, data: dict, workload: Workload) -> bool:
        workflow = WORKFLOWS[workload]
        status = data.get(workflow.status)
        if status in {
            self.statuses.PENDING.value,
            self.statuses.IN_PROGRESS.value,
        }:
            return True
        if self.needs_cancellation(data, workload):
            return True
        if not has_runtime(data, workload):
            return False
        turn = self.turn(data, workload)
        return bool(turn.actions or turn.cleanup)

    def needs_cancellation(self, data: dict, workload: Workload) -> bool:
        return data.get(
            WORKFLOWS[workload].status
        ) == self.statuses.CANCELLED.value and current_job(data, workload).get(
            "status"
        ) not in {
            self.statuses.CANCELLED.value,
            self.statuses.COMPLETED.value,
            self.statuses.FAILED.value,
        }

    def renew_claim(self, workload: Workload, baseline: dict) -> bool:
        project_id, record_id = self._identity(baseline, workload)
        expected = self.turn(baseline, workload)
        renewed = False

        def change(raw: JsonDocument | None) -> dict | None:
            nonlocal renewed
            renewed = False
            if (
                not isinstance(raw, dict)
                or attempt_id(raw, workload) != expected.attempt
            ):
                return None
            current = self.turn(raw, workload)
            if (
                current.claim != expected.claim
                or current.claim is None
                or current.lease_until <= self.clock()
            ):
                return None
            current.lease_until = self.clock() + self.claim_seconds
            self._set_turn(raw, workload, current)
            renewed = True
            return raw

        self.processor(workload, project_id).mutate(record_id, change)
        return renewed

    def mark_submission_started(
        self, workload: Workload, baseline: dict
    ) -> bool:
        project_id, record_id = self._identity(baseline, workload)
        expected = self.turn(baseline, workload)
        marked = False

        def change(raw: JsonDocument | None) -> dict | None:
            nonlocal marked
            marked = False
            if (
                not isinstance(raw, dict)
                or attempt_id(raw, workload) != expected.attempt
                or raw.get(WORKFLOWS[workload].status)
                != self.statuses.PENDING.value
            ):
                return None
            turn = self.turn(raw, workload)
            if (
                turn.claim != expected.claim
                or turn.claim is None
                or turn.revision != expected.revision
                or turn.lease_until <= self.clock()
                or turn.submission_pending
            ):
                return None
            turn.submission_pending = True
            self._set_turn(raw, workload, turn)
            marked = True
            return raw

        self.processor(workload, project_id).mutate(record_id, change)
        return marked

    def begin(
        self,
        workload: Workload,
        record: JobRecord,
        *,
        cancel: bool = False,
        request_id: str | None = None,
    ) -> JobRecord:
        incoming = record.model_dump(mode="json")
        project_id, record_id = self._identity(incoming, workload)
        workflow = WORKFLOWS[workload]

        def change(raw: JsonDocument | None) -> dict | None:
            if raw is not None and not isinstance(raw, dict):
                raise ValueError("Job metadata must be an object")
            data = raw
            if data is not None and data.get(LEGACY_HANDOFFS_KEY, {}).get(
                workload.value
            ):
                raise RuntimeError(
                    "Legacy task handoff requires operator verification"
                )
            if cancel:
                if data is None:
                    raise FileNotFoundError(
                        "Job was removed before cancellation"
                    )
                if attempt_id(incoming, workload) != attempt_id(
                    data, workload
                ):
                    raise ValueError(
                        "Cancellation refers to an older execution"
                    )
                if data.get(workflow.status) not in {
                    self.statuses.PENDING.value,
                    self.statuses.IN_PROGRESS.value,
                    self.statuses.CANCELLED.value,
                }:
                    return None
                ensure_pending_identity(data, workload, self.config)
                turn = self.turn(data, workload)
                data[workflow.status] = self.statuses.CANCELLED.value
                data[workflow.message] = MetadataUtils.append_status_message(
                    data.get(workflow.message), "Cancellation requested"
                )
            else:
                handled_request_ids: list[str] = []
                if data is not None:
                    old_turn = data.get(RUNTIME_KEY, {}).get(
                        workload.value, {}
                    )
                    handled_request_ids = list(
                        old_turn.get("handled_request_ids") or []
                    )
                    old_request_id = old_turn.get("request_id")
                    if old_request_id and old_request_id not in (
                        handled_request_ids
                    ):
                        handled_request_ids.append(old_request_id)
                    if request_id and request_id in handled_request_ids:
                        return None
                    if self.needs_processing(data, workload):
                        if request_id:
                            raise RuntimeError(
                                "Another execution is active; follow-on work "
                                "must wait rather than losing its request"
                            )
                        return None
                    if attempt_id(incoming, workload) and attempt_id(
                        incoming, workload
                    ) != attempt_id(data, workload):
                        raise ValueError(
                            "Submission refers to an older execution"
                        )
                data = data or incoming.copy()
                protected = set().union(
                    *(
                        item.fields | item.outputs
                        for item in WORKFLOWS.values()
                        if item.metadata_type == workflow.metadata_type
                    ),
                    FOREIGN_FIELDS.get(workflow.metadata_type, ()),
                )
                data.update(
                    {
                        key: value
                        for key, value in incoming.items()
                        if key not in protected and key != RUNTIME_KEY
                    }
                )
                data.update(
                    {
                        key: incoming[key]
                        for key in workflow.fields
                        if key in incoming
                        and key not in {workflow.job, workflow.current_task}
                    }
                )
                clear_current_identity(data, workload)
                data[workflow.status] = self.statuses.PENDING.value
                ensure_pending_identity(data, workload, self.config)
                if workload == Workload.ZIP:
                    # Earlier zip jobs keep status and dates, not histories
                    # nothing reads, so repeated zips stay queueable.
                    for job in data.get(workflow.job) or []:
                        if job.get("taskId") != data.get(
                            workflow.current_task
                        ):
                            job["logs"] = ""
                turn = RuntimeTurn(
                    attempt=attempt_id(data, workload),
                    backend=self.config.runner_type,
                    request_id=request_id,
                    handled_request_ids=handled_request_ids
                    + ([request_id] if request_id else []),
                )
            turn.revision += 1
            turn.claim = None
            turn.lease_until = 0
            turn.next_poll = self.clock()
            # A new request starts a fresh retry budget.
            turn.failures = 0
            self._set_turn(data, workload, turn)
            return data

        result = self.processor(workload, project_id).mutate(record_id, change)
        if not isinstance(result, dict):
            raise RuntimeError(
                "Job submission did not produce a durable record"
            )
        return workflow.model.model_validate(result)

    def claim(self, workload: Workload, message: dict) -> dict | None:
        project_id, record_id = self._identity(message, workload)
        claim = MetadataUtils.generate_id()
        accepted = False

        def change(raw: JsonDocument | None) -> dict | None:
            nonlocal accepted
            accepted = False
            if raw is None:
                return None
            if not isinstance(raw, dict):
                raise ValueError("Job metadata must be an object")
            if raw.get(LEGACY_HANDOFFS_KEY, {}).get(workload.value):
                return None
            if (
                not has_runtime(raw, workload)
                and raw.get(WORKFLOWS[workload].status)
                == self.statuses.PENDING.value
                and message.get(WORKFLOWS[workload].status)
                == self.statuses.IN_PROGRESS.value
            ):
                return None
            if attempt_id(raw, workload) != attempt_id(message, workload):
                return None
            if not self.needs_processing(raw, workload):
                return None
            previous_job = current_job(raw, workload)
            fresh_identity = not (
                previous_job.get("jobId") and previous_job.get("taskId")
            )
            if raw.get(WORKFLOWS[workload].status) == (
                self.statuses.PENDING.value
            ) and previous_job.get("status") in {
                self.statuses.COMPLETED.value,
                self.statuses.FAILED.value,
                self.statuses.CANCELLED.value,
            }:
                clear_current_identity(raw, workload)
                fresh_identity = True
            ensure_pending_identity(raw, workload, self.config)
            turn = self.turn(raw, workload)
            if fresh_identity:
                turn.submission_pending = False
            if turn.backend != self.config.runner_type:
                raise RuntimeError(
                    "Job backend differs from the configured runner"
                )
            if turn.claim and turn.lease_until > self.clock():
                return None
            if turn.failures and turn.next_poll > self.clock():
                # Backing off after a failed turn; recovery re-enqueues it.
                return None
            turn.revision += 1
            turn.claim = claim
            turn.lease_until = self.clock() + self.claim_seconds
            self._set_turn(raw, workload, turn)
            accepted = True
            return raw

        result = self.processor(workload, project_id).mutate(record_id, change)
        if not accepted:
            self.logger.info(
                "Ignoring removed, stale, terminal, or already claimed %s job %s",
                workload.value,
                record_id,
            )
            return None
        return result

    def handle_legacy_handoff(
        self,
        workload: Workload,
        message: dict,
        verify: Callable[[dict], bool],
    ) -> str:
        workflow = WORKFLOWS[workload]
        if message.get(workflow.status) != self.statuses.IN_PROGRESS.value:
            return "ignored"
        project_id, record_id = self._identity(message, workload)
        job = current_job(message, workload)
        task_id, job_id = job.get("taskId"), job.get("jobId")
        if not (
            isinstance(task_id, str)
            and task_id.startswith(f"{workflow.prefix}-")
            and isinstance(job_id, str)
            and all(
                value
                and len(value) <= 64
                and all(char.isalnum() or char in "-_." for char in value)
                for value in (task_id, job_id)
            )
            and job.get("projectId") == project_id
            and job.get(workflow.key) == record_id
            and job.get("status") == self.statuses.IN_PROGRESS.value
        ):
            return "ignored"
        metadata = self.processor(workload, project_id)
        try:
            snapshot = metadata.load(record_id)
        except FileNotFoundError:
            return "ignored"
        if (
            not isinstance(snapshot, dict)
            or has_runtime(snapshot, workload)
            or snapshot.get(workflow.status) != self.statuses.PENDING.value
        ):
            return "ignored"
        current = current_job(snapshot, workload)
        pointer = (
            snapshot.get(workflow.current_task)
            if workflow.current_task
            else current.get("taskId")
        )
        if workload == Workload.INFERENCE and pointer and pointer != task_id:
            return "ignored"
        proven = bool(
            workload == Workload.INFERENCE
            and pointer == task_id
            and current.get("status")
            not in {
                self.statuses.COMPLETED.value,
                self.statuses.FAILED.value,
                self.statuses.CANCELLED.value,
            }
        )
        if proven:
            try:
                proven = verify(job)
            except Exception as error:
                self.logger.warning(
                    "Legacy task verification failed for %s (%s)",
                    workload.value,
                    type(error).__name__,
                )
                proven = False
        outcome = "ignored"
        verified_job = {
            "jobId": job_id,
            "taskId": task_id,
            "projectId": project_id,
            workflow.key: record_id,
            "status": self.statuses.IN_PROGRESS.value,
        }
        if workload == Workload.ZIP:
            verified_job["imageLayerId"] = snapshot.get("imageLayerId")
            verified_job[
                "dstZipPath"
            ] = f"{MetadataUtils.hash_string(project_id)}/{task_id}"

        def change(raw: JsonDocument | None) -> dict | None:
            nonlocal outcome
            outcome = "ignored"
            if (
                not isinstance(raw, dict)
                or has_runtime(raw, workload)
                or raw.get(workflow.status) != self.statuses.PENDING.value
                or current_job(raw, workload) != current
                or (
                    workflow.current_task
                    and raw.get(workflow.current_task) != pointer
                )
            ):
                return None
            held = raw.setdefault(LEGACY_HANDOFFS_KEY, {}).setdefault(
                workload.value, []
            )
            identity = {"jobId": job_id, "taskId": task_id}
            if not proven or any(item != identity for item in held):
                if identity not in held:
                    held.append(identity)
                marker = "Legacy task handoff needs operator verification"
                raw[workflow.message] = MetadataUtils.upsert_status_message(
                    raw.get(workflow.message), marker, marker
                )
                outcome = "held"
                return raw
            if workflow.current_task:
                raw[workflow.job] = [
                    item
                    for item in raw.get(workflow.job) or []
                    if item.get("taskId") != task_id
                ] + [verified_job]
                raw[workflow.current_task] = task_id
            else:
                raw[workflow.job] = verified_job
            raw[workflow.status] = self.statuses.IN_PROGRESS.value
            raw[LEGACY_HANDOFFS_KEY].pop(workload.value, None)
            self._set_turn(
                raw,
                workload,
                RuntimeTurn(attempt=task_id, backend=self.config.runner_type),
            )
            outcome = "adopted"
            return raw

        metadata.mutate(record_id, change)
        return outcome

    def _update_claim(
        self,
        workload: Workload,
        baseline: dict,
        update: Callable[[dict, RuntimeTurn], None],
    ) -> dict | None:
        project_id, record_id = self._identity(baseline, workload)
        expected = self.turn(baseline, workload)
        accepted = False

        def change(raw: JsonDocument | None) -> dict | None:
            nonlocal accepted
            accepted = False
            if (
                not isinstance(raw, dict)
                or attempt_id(raw, workload) != expected.attempt
            ):
                return None
            turn = self.turn(raw, workload)
            if (
                turn.claim != expected.claim
                or turn.revision != expected.revision
                or turn.lease_until <= self.clock()
            ):
                return None
            status_field = WORKFLOWS[workload].status
            if raw.get(status_field) != baseline.get(status_field) and raw.get(
                status_field
            ) in {
                self.statuses.COMPLETED.value,
                self.statuses.FAILED.value,
                self.statuses.CANCELLED.value,
            }:
                return None
            update(raw, turn)
            turn.revision += 1
            self._set_turn(raw, workload, turn)
            accepted = True
            return raw

        result = self.processor(workload, project_id).mutate(record_id, change)
        if not accepted:
            self.logger.info(
                "Discarding fenced %s update for %s", workload.value, record_id
            )
            return None
        return result

    def commit(
        self,
        workload: Workload,
        baseline: dict,
        output: JobRecord,
        cleanup: list[TaskIdentity],
    ) -> dict | None:
        workflow = WORKFLOWS[workload]
        values = output.model_dump(mode="json")

        def update(data: dict, turn: RuntimeTurn) -> None:
            if attempt_id(values, workload) != turn.attempt:
                raise ValueError(
                    "Processor changed the current execution identity"
                )
            if data.get(workflow.status) in {
                self.statuses.COMPLETED.value,
                self.statuses.FAILED.value,
                self.statuses.CANCELLED.value,
            } and values.get(workflow.status) != data.get(workflow.status):
                raise ValueError("A terminal execution cannot change status")
            data.update(
                {
                    key: values[key]
                    for key in workflow.fields | workflow.outputs
                    if key in values and values[key] != baseline.get(key)
                }
            )
            pending = {(item.job_id, item.task_id) for item in turn.cleanup}
            for item in cleanup:
                if (item.job_id, item.task_id) not in pending:
                    turn.cleanup.append(item)
                    pending.add((item.job_id, item.task_id))
            turn.error = None
            turn.failures = 0
            status = data.get(workflow.status)
            if status != self.statuses.PENDING.value:
                turn.submission_pending = False
            job = current_job(data, workload)
            if (
                status == self.statuses.FAILED.value
                and job.get("status") == self.statuses.PENDING.value
            ):
                # The task was never accepted, so close the execution record
                # begin() created; a retry then gets a new identity.
                job["status"] = status
                job["completedDate"] = MetadataUtils.get_timestamp()
            if (
                workload == Workload.IMAGERY
                and status == self.statuses.COMPLETED.value
                and data.get("buildingFootprintsUrl")
            ):
                turn.actions[
                    "footprints"
                ] = MetadataUtils.generate_deterministic_id(
                    "imagery-footprints", data["projectId"], turn.attempt
                )
            elif workload == Workload.TRAINING:
                if status == self.statuses.COMPLETED.value and data.get(
                    "autoRunInference"
                ):
                    turn.actions[
                        "inference"
                    ] = f"training:{turn.attempt}:inference"
                elif status in {
                    self.statuses.FAILED.value,
                    self.statuses.CANCELLED.value,
                } and data.get("trainingOutputPath"):
                    turn.actions["zip"] = f"training:{turn.attempt}:zip"
            elif (
                workload == Workload.INFERENCE
                and status
                in {
                    self.statuses.COMPLETED.value,
                    self.statuses.FAILED.value,
                    self.statuses.CANCELLED.value,
                }
                and data.get("inferenceOutputPath")
            ):
                turn.actions["zip"] = f"inference:{turn.attempt}:zip"

        return self._update_claim(workload, baseline, update)

    def complete_action(
        self, workload: Workload, baseline: dict, action: str
    ) -> dict | None:
        def update(data: dict, turn: RuntimeTurn) -> None:
            if action == "cleanup":
                turn.cleanup = []
            else:
                turn.actions.pop(action, None)
            turn.failures = 0
            if turn.error:
                field = WORKFLOWS[workload].message
                data[field] = MetadataUtils.append_status_message(
                    data.get(field), f"Deferred {action} action completed"
                )
                turn.error = None

        return self._update_claim(workload, baseline, update)

    def release(
        self,
        workload: Workload,
        baseline: dict,
        error: Exception | None = None,
    ) -> dict | None:
        def update(data: dict, turn: RuntimeTurn) -> None:
            turn.claim = None
            turn.lease_until = 0
            if error is None:
                turn.next_poll = self.clock() + RETRY_DELAY_SECONDS
                return
            turn.failures += 1
            turn.next_poll = self.clock() + min(
                RETRY_DELAY_SECONDS * 2 ** (turn.failures - 1),
                MAX_RETRY_DELAY_SECONDS,
            )
            turn.error = (
                f"{INTERRUPTED_PREFIX} ({type(error).__name__}); "
                "reconciliation pending"
            )
            field = WORKFLOWS[workload].message
            data[field] = MetadataUtils.upsert_status_message(
                data.get(field), turn.error, INTERRUPTED_PREFIX
            )

        return self._update_claim(workload, baseline, update)

    def enqueue(self, workload: Workload, data: dict) -> None:
        workflow = WORKFLOWS[workload]
        client = AzureQueueHandler(
            self.config.queue_config["queue_connection_string"],
            self.config.queue_config[workflow.queue],
            self.config.queue_config["queue_account_url"],
        )
        client.put_message(queue_payload(workload, data))

    def mark_delivery_interrupted(
        self, workload: Workload, message: dict
    ) -> None:
        project_id, record_id = self._identity(message, workload)
        outcome = "ignored"

        def change(raw: JsonDocument | None) -> dict | None:
            nonlocal outcome
            outcome = "ignored"
            if not isinstance(raw, dict) or attempt_id(
                raw, workload
            ) != attempt_id(message, workload):
                return None
            if not self.needs_processing(raw, workload):
                return None
            if raw.get(LEGACY_HANDOFFS_KEY, {}).get(workload.value):
                return None
            if not has_runtime(raw, workload):
                if workload != Workload.IMAGERY:
                    return None
                # Before job state, a poisoned image layer was failed; keep
                # that for layers from then instead of reviving them.
                self._fail_legacy_delivery(raw, workload)
                outcome = "failed"
                return raw
            ensure_pending_identity(raw, workload, self.config)
            turn = self.turn(raw, workload)
            turn.error = "Queue delivery interrupted; reconciliation pending"
            if not turn.failures:
                # Recover now, unless a failing turn already set a backoff.
                turn.next_poll = 0
            self._set_turn(raw, workload, turn)
            outcome = "recorded"
            return raw

        self.processor(workload, project_id).mutate(record_id, change)
        self.logger.warning(
            {
                "recorded": "Recorded interrupted %s queue delivery for %s",
                "failed": "Failed %s record %s after repeated delivery "
                "failures",
                "ignored": "Ignored %s queue delivery for %s: finished, "
                "superseded or written before job state",
            }[outcome],
            workload.value,
            record_id,
        )

    def _fail_legacy_delivery(self, data: dict, workload: Workload) -> None:
        workflow = WORKFLOWS[workload]
        failed = self.statuses.FAILED.value
        data[workflow.status] = failed
        job = current_job(data, workload)
        if job and job.get("status") not in {
            self.statuses.COMPLETED.value,
            failed,
            self.statuses.CANCELLED.value,
        }:
            job["status"] = failed
            job["completedDate"] = MetadataUtils.get_timestamp()
        data[workflow.message] = MetadataUtils.append_status_message(
            data.get(workflow.message),
            "Processing failed after repeated delivery failures",
        )

    def reconcile_queues(self) -> int:
        """Re-enqueue unfinished records whose queue message may be lost.

        Each metadata type is read once per run, even when several workloads
        share it. A failing record or scan must not starve the others: all
        are attempted, then any failures are raised together.
        """
        count = 0
        failures: list[Exception] = []
        scans: dict[str, list[dict] | None] = {}
        for workload in Workload:
            metadata_type = WORKFLOWS[workload].metadata_type
            if metadata_type not in scans:
                try:
                    scans[metadata_type] = self.processor(
                        workload, None
                    ).load_all()
                except Exception as error:
                    scans[metadata_type] = None
                    failures.append(error)
                    self.logger.error(
                        "Could not scan %s records for queue recovery (%s)",
                        metadata_type.lower(),
                        type(error).__name__,
                    )
            for data in scans[metadata_type] or []:
                try:
                    if self._recover_queue_message(workload, data):
                        count += 1
                except Exception as error:
                    failures.append(error)
                    self.logger.error(
                        "Could not recover the %s queue message for %s (%s)",
                        workload.value,
                        self._record_label(data, workload),
                        type(error).__name__,
                    )
        if failures:
            raise RuntimeError(
                f"Queue recovery failed for {len(failures)} item(s) after "
                f"re-enqueueing {count}"
            ) from failures[0]
        return count

    def _recover_queue_message(self, workload: Workload, data: dict) -> bool:
        if workload in {Workload.TRAINING, Workload.EMBEDDING} and (
            data.get("modelType") == "embedding"
        ) != (workload == Workload.EMBEDDING):
            return False
        if not self.needs_processing(data, workload):
            return False
        if not has_runtime(data, workload):
            # Written before job state: its own queue message still drives
            # it, and recovery must not revive old stuck work on upgrade.
            return False
        turn = self.turn(data, workload)
        if (
            turn.backend != self.config.runner_type
            or max(turn.lease_until, turn.next_poll) > self.clock()
        ):
            return False
        self.enqueue(workload, data)
        return True

    def _record_label(self, data: dict, workload: Workload) -> str:
        try:
            return "/".join(self._identity(data, workload))
        except (AttributeError, ValueError):
            return "a record without valid identifiers"


class JobClaimRenewal:
    """Renew only a persisted coordination lease; timers/Docker own progress."""

    def __init__(
        self,
        repository: JobStateRepository,
        workload: Workload,
        baseline: dict,
    ) -> None:
        self.repository = repository
        self.workload = workload
        self.baseline = baseline
        self.stop = Event()
        self.error: Exception | None = None
        self.thread = Thread(
            target=self._renew, daemon=True, name="haste-job-claim-renewal"
        )

    def start(self) -> None:
        self.thread.start()

    def _renew(self) -> None:
        while not self.stop.wait(self.repository.renewal_interval_seconds):
            try:
                if not self.repository.renew_claim(
                    self.workload, self.baseline
                ):
                    self.error = RuntimeError(
                        "Processing claim is no longer owned"
                    )
                    return
            except Exception as error:
                self.error = error
                self.repository.logger.error(
                    "Job claim renewal failed (%s)", type(error).__name__
                )
                return

    def check(self) -> None:
        if self.error is not None:
            raise RuntimeError(
                "Processing claim renewal failed"
            ) from self.error

    def close(self) -> None:
        self.stop.set()
        self.thread.join(timeout=5)


def queue_payload(workload: Workload, data: dict) -> str:
    """Serialize a wake-up record within the Azure queue message limit.

    Consumers reload the stored record, so the queued copy omits finished
    jobs' logs and trims histories into the room the record leaves.
    """
    workflow = WORKFLOWS[workload]
    record = workflow.model.model_validate(data).model_dump(mode="json")
    histories = [(record, workflow.message)]
    jobs = record.get(workflow.job)
    if isinstance(jobs, list):
        for job in jobs:
            if "logs" not in job:
                continue
            if job.get("taskId") == record.get(workflow.current_task):
                histories.append((job, "logs"))
            else:
                job["logs"] = ""
    try:
        return MetadataUtils.fit_queue_payload(record, histories)
    except ValueError:
        if not (isinstance(jobs, dict) and jobs.get("logs")):
            raise
    # Every poll reads the task's current logs again.
    jobs["logs"] = None
    return MetadataUtils.fit_queue_payload(record, histories)


def persist_and_enqueue(
    record: JobRecord,
    workload: Workload,
    config: Config,
    queue: AzureQueueHandler,
    *,
    cancel: bool = False,
    request_id: str | None = None,
) -> JobRecord:
    repository = JobStateRepository(config)
    saved = repository.begin(
        workload, record, cancel=cancel, request_id=request_id
    )
    queue.put_message(
        queue_payload(workload, saved.model_dump(mode="json")),
        visibility_timeout=1 if cancel else 0,
    )
    return saved
