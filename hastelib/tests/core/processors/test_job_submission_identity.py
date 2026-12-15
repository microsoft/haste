# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License.

import json
from importlib import import_module
from types import SimpleNamespace

import pytest
from hastegeo.core.models.projects import Model
from hastegeo.core.processors.job_queue import JobQueueProcessor
from hastegeo.core.processors.job_state import (
    WORKFLOWS,
    JobRecord,
    TaskIdentity,
    Workload,
    current_job,
)
from hastegeo.core.runners.deferred_cleanup import DeferredCleanupRunner
from hastegeo.core.runners.submission import TaskSubmissionPendingError
from hastegeo.core.utils.metadata import MetadataUtils
from msrest.exceptions import ClientRequestError, ValidationError
from requests.exceptions import ReadTimeout

from hastelib.tests.core.processors.test_job_state import load, record
from hastelib.tests.core.runners.test_azure_batch_node_errors import (
    _batch_error,
)

PROCESSORS = [
    (
        Workload.TRAINING,
        "train",
        "TrainPostprocessor",
        "_execute_training",
        "_create_experiment_config",
    ),
    (
        Workload.INFERENCE,
        "inference",
        "InferencePostprocessor",
        "_execute_inference",
        "_create_inference_config",
    ),
    (
        Workload.EMBEDDING,
        "embedding",
        "EmbeddingPostprocessor",
        "_execute_embedding",
        "_create_embedding_config",
    ),
    (
        Workload.IMAGERY,
        "imagery",
        "ImageryPostProcessor",
        "_execute_image_preprocess",
        None,
    ),
    (
        Workload.ZIP,
        "artifacts",
        "ArtifactProcessor",
        "submit_zip_job",
        "prepare_zip_job",
    ),
]


class RecordingPredictionLock:
    def __init__(
        self,
        calls: list[tuple[str, str, str]],
        source: str,
        project: str,
        model: str,
    ) -> None:
        self.calls = calls
        self.source = source
        self.project = project
        self.model = model

    def __enter__(self) -> "RecordingPredictionLock":
        self.calls.append((self.source, self.project, self.model))
        return self

    def __exit__(self, *args) -> None:
        return None

    def renew(self) -> None:
        pass


@pytest.fixture(autouse=True)
def prediction_locks(mocker) -> list[tuple[str, str, str]]:
    calls: list[tuple[str, str, str]] = []

    def lock(source: str):
        def acquire(config, project_id: str, model_id: str):
            return RecordingPredictionLock(calls, source, project_id, model_id)

        return acquire

    mocker.patch(
        "hastegeo.core.processors.inference.prediction_edit_lock",
        new=lock("start"),
    )
    mocker.patch(
        "hastegeo.core.processors.job_queue.prediction_edit_lock",
        new=lock("commit"),
    )
    return calls


@pytest.fixture(params=PROCESSORS, ids=[item[0].value for item in PROCESSORS])
def submission(state, mocker, request) -> SimpleNamespace:
    workload, module_name, class_name, method, prepare = request.param
    incoming = record(workload)
    if workload == Workload.INFERENCE:
        incoming.status = "Processed"
        incoming.inferenceTotalSteps = 7
    message = state.repository.begin(workload, incoming).model_dump(
        mode="json"
    )
    pending = current_job(message, workload)
    module = import_module(f"hastegeo.core.processors.{module_name}")
    runner = mocker.Mock(config=state.config)
    runner.add_task.return_value = ("routed-job", pending["taskId"])
    mocker.patch.object(module, "UnifiedRunner", return_value=runner)
    storage_type = (
        "UnifiedArtifactStorage"
        if workload == Workload.ZIP
        else "UnifiedDataLayer"
    )
    storage = mocker.patch.object(module, storage_type).return_value
    storage.get_file_remote_path.return_value = (
        "https://account.blob.core.windows.net/data/"
        f"{MetadataUtils.hash_string('project')}/config.yaml?unit-test"
    )
    zip_model = Model(
        projectId="project", modelId="model", name="name", status="Processed"
    )
    if workload == Workload.ZIP:
        state.repository.processor(Workload.TRAINING, "project").save(
            "model", zip_model.model_dump(mode="json")
        )

    def build_processor(data: dict) -> tuple[JobRecord, object]:
        model = WORKFLOWS[workload].model.model_validate(data)
        if workload == Workload.ZIP:
            processor = module.ArtifactProcessor(
                config=state.config,
                partition_key="project",
                model_artifacts=model,
                model=zip_model,
            )
        else:
            processor = getattr(module, class_name)(model, config=state.config)
        if prepare:
            mocker.patch.object(
                processor,
                prepare,
                return_value={"config": {"file_path": "inputs/config.yaml"}},
            )
        return model, processor

    model, processor = build_processor(message)
    return SimpleNamespace(
        workload=workload,
        message=message,
        pending=pending,
        runner=runner,
        model=model,
        processor=processor,
        method=method,
        build_processor=build_processor,
    )


@pytest.mark.parametrize("submission_fails", [False, True])
def test_processors_reuse_pending_ids_and_accept_batch_routed_job_ids(
    submission, submission_fails: bool
) -> None:
    workload = submission.workload
    pending, model = submission.pending, submission.model
    runner, processor = submission.runner, submission.processor
    method = submission.method
    if submission_fails:
        runner.add_task.side_effect = ReadTimeout("provider response lost")

    if submission_fails:
        with pytest.raises(TaskSubmissionPendingError):
            getattr(processor, method)()
        assert (
            current_job(model.model_dump(mode="json"), workload)["taskId"]
            == pending["taskId"]
        )
        assert (
            model.model_dump(mode="json")[WORKFLOWS[workload].status]
            == "Queued"
        )
        return
    output = getattr(processor, method)()

    assert runner.add_task.call_count == 1
    assert runner.add_task.call_args.kwargs["job_id"] == pending["jobId"]
    assert runner.add_task.call_args.kwargs["task_id"] == pending["taskId"]
    values = output.model_dump(mode="json")
    assert current_job(values, workload)["jobId"] == "routed-job"
    assert current_job(values, workload)["taskId"] == pending["taskId"]
    assert values[WORKFLOWS[workload].status] == "InProgress"
    if WORKFLOWS[workload].current_task:
        assert len(values[WORKFLOWS[workload].job]) == 1


def test_recovered_submission_reconstructs_metadata_without_resubmitting(
    submission,
) -> None:
    workload = submission.workload
    job = submission.pending
    submission.processor.runner = DeferredCleanupRunner(
        submission.runner,
        resolved=(job["jobId"], job["taskId"], "routed-job"),
    )

    output = getattr(submission.processor, submission.method)()

    values = output.model_dump(mode="json")
    current = current_job(values, workload)
    assert values[WORKFLOWS[workload].status] == "InProgress"
    assert current["jobId"] == "routed-job"
    assert current["taskId"] == job["taskId"]
    if workload == Workload.ZIP:
        assert current["dstZipPath"]
    submission.runner.add_task.assert_not_called()


@pytest.fixture
def submission_queue(state, mocker, submission) -> JobQueueProcessor:
    processor = JobQueueProcessor(state.config, repository=state.repository)

    def process_current(
        workload: Workload, baseline: dict
    ) -> tuple[JobRecord, list[TaskIdentity]]:
        assert workload == submission.workload
        _, current = submission.build_processor(baseline)
        return getattr(current, submission.method)(), []

    mocker.patch.object(
        processor, "_process_current", side_effect=process_current
    )
    return processor


@pytest.mark.parametrize(
    "error",
    [
        ReadTimeout("provider response lost"),
        ClientRequestError(
            "Batch request failed", ReadTimeout("provider response lost")
        ),
    ],
)
def test_queue_recovers_ambiguous_submission_with_the_same_pending_identity(
    state,
    submission,
    submission_queue,
    prediction_locks: list[tuple[str, str, str]],
    error: Exception,
) -> None:
    workload = submission.workload
    submission.runner.add_task.side_effect = [
        error,
        ("routed-job", submission.pending["taskId"]),
    ]

    # Recorded with a backoff, so the delivery itself does not fail.
    submission_queue.process(workload, submission.message)

    current = load(state, workload)
    assert current[WORKFLOWS[workload].status] == "Queued"
    assert current_job(current, workload) == submission.pending
    turn = state.repository.turn(current, workload)
    assert turn.claim is None
    assert "reconciliation pending" in turn.error
    state.now.value += 31
    assert state.repository.reconcile_queues() == 1

    submission_queue.process(workload, submission.message)

    current = load(state, workload)
    assert current[WORKFLOWS[workload].status] == "InProgress"
    assert current_job(current, workload)["jobId"] == "routed-job"
    assert (
        current_job(current, workload)["taskId"]
        == submission.pending["taskId"]
    )
    assert submission.runner.add_task.call_count == 2
    for call in submission.runner.add_task.call_args_list:
        assert call.kwargs["job_id"] == submission.pending["jobId"]
        assert call.kwargs["task_id"] == submission.pending["taskId"]
    submission.runner.cleanup_task.assert_not_called()
    if workload == Workload.INFERENCE:
        assert ("commit", "project", "model") in prediction_locks


@pytest.mark.parametrize(
    "failure", ["identity", "authorization", "configuration", "validation"]
)
def test_deterministic_submission_failure_is_terminal_and_not_reenqueued(
    state, submission, submission_queue, failure: str
) -> None:
    if failure == "authorization":
        error = _batch_error("AuthorizationFailure", 403)
        error.message = "AuthorizationFailure"
    elif failure == "configuration":
        error = KeyError("batch_url")
    elif failure == "validation":
        error = ValidationError("required", "task_id", "")
    else:
        error = ValueError(
            "Local execution identity already has another request"
        )
    submission.runner.add_task.side_effect = error
    workload = submission.workload

    submission_queue.process(workload, submission.message)

    current = load(state, workload)
    assert current[WORKFLOWS[workload].status] == "Failed"
    assert (
        current_job(current, workload)["taskId"]
        == submission.pending["taskId"]
    )
    assert not state.repository.needs_processing(current, workload)
    assert state.repository.turn(current, workload).claim is None
    state.now.value += 31
    assert state.repository.reconcile_queues() == 0
    submission_queue.process(workload, submission.message)
    submission.runner.add_task.assert_called_once()
    submission.runner.cleanup_task.assert_not_called()


def test_submission_rejection_cannot_overwrite_racing_cancellation(
    state, submission, submission_queue
) -> None:
    workload = submission.workload

    def reject_after_cancel(**kwargs) -> None:
        state.repository.begin(
            workload,
            WORKFLOWS[workload].model.model_validate(submission.message),
            cancel=True,
        )
        raise ValueError("provider rejected the submission")

    submission.runner.add_task.side_effect = reject_after_cancel

    submission_queue.process(workload, submission.message)

    current = load(state, workload)
    assert current[WORKFLOWS[workload].status] == "Cancelled"
    assert (
        current_job(current, workload)["taskId"]
        == submission.pending["taskId"]
    )
    assert state.repository.needs_cancellation(current, workload)
    submission.runner.cleanup_task.assert_not_called()


@pytest.mark.parametrize(
    "workload,module_name,class_name,method",
    [
        (Workload.TRAINING, "train", "TrainPreprocessor", "send_to_queue"),
        (
            Workload.INFERENCE,
            "inference",
            "InferencePreprocessor",
            "send_to_queue",
        ),
        (
            Workload.EMBEDDING,
            "embedding",
            "EmbeddingPreprocessor",
            "send_to_queue",
        ),
        (
            Workload.IMAGERY,
            "imagery",
            "ImageryPreProcessor",
            "queue_for_processing",
        ),
        (Workload.ZIP, "artifacts", "ArtifactProcessor", "send_to_zip_queue"),
    ],
)
def test_every_preprocessor_persists_identity_before_sending_a_message(
    state,
    mocker,
    prediction_locks: list[tuple[str, str, str]],
    workload: Workload,
    module_name: str,
    class_name: str,
    method: str,
) -> None:
    module = import_module(f"hastegeo.core.processors.{module_name}")
    queue = mocker.patch.object(module, "AzureQueueHandler").return_value
    if workload == Workload.ZIP:
        mocker.patch.object(module, "UnifiedArtifactStorage")
        mocker.patch.object(module, "UnifiedRunner")
        processor = module.ArtifactProcessor(
            config=state.config,
            partition_key="project",
            model_artifacts=record(workload),
        )
    else:
        if workload == Workload.INFERENCE:
            model = record(workload)
            model.status = "Processed"
            model.inferenceStatus = "Processed"
            state.repository.processor(Workload.TRAINING, "project").save(
                "model", model.model_dump(mode="json")
            )
        processor = getattr(module, class_name)(
            record(workload), config=state.config
        )

    def assert_durable(body: str, **kwargs) -> None:
        message = json.loads(body)
        stored = current_job(load(state, workload), workload)
        queued = current_job(message, workload)
        assert stored["taskId"]
        if queued:
            assert queued == stored
        else:
            assert workload == Workload.INFERENCE
            assert (
                message[WORKFLOWS[workload].current_task] == stored["taskId"]
            )
        assert load(state, workload)[WORKFLOWS[workload].status] == "Queued"

    queue.put_message.side_effect = assert_durable
    getattr(processor, method)()
    queue.put_message.assert_called_once()
    if workload == Workload.INFERENCE:
        assert ("start", "project", "model") in prediction_locks
