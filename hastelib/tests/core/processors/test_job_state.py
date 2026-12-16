# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License.

import json
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy

import pytest
from hastegeo.core.models.projects import ImageLayer, Model, ModelArtifacts
from hastegeo.core.processors.job_state import (
    RUNTIME_KEY,
    WORKFLOWS,
    JobStateRepository,
    Workload,
    attempt_id,
    current_job,
    ensure_pending_identity,
    persist_and_enqueue,
)
from hastegeo.core.processors.metadata import MetadataProcessor


def record(workload: Workload):
    values = {
        "projectId": "project",
        "imageLayerId": "layer",
        "status": "Queued",
        "name": "Original",
        "totalSteps": 2,
    }
    if workload == Workload.IMAGERY:
        return ImageLayer(**values)
    if workload == Workload.ZIP:
        return ModelArtifacts(
            projectId="project", modelId="model", zipStatus="Queued"
        )
    return Model(
        **values,
        modelId="model",
        autoRunInference=False,
        maxEpochs="1",
        modelType="embedding" if workload == Workload.EMBEDDING else "trained",
        inferenceStatus="Queued" if workload == Workload.INFERENCE else None,
    )


def accepted(state, workload: Workload = Workload.TRAINING) -> dict:
    saved = state.repository.begin(workload, record(workload))
    return saved.model_dump(mode="json")


def load(state, workload: Workload = Workload.TRAINING) -> dict:
    return state.repository.processor(workload, "project").load(
        "layer" if workload == Workload.IMAGERY else "model"
    )


def output_for(baseline: dict, workload: Workload, status: str):
    values = deepcopy(baseline)
    values[WORKFLOWS[workload].status] = status
    current_job(values, workload)["status"] = status
    return WORKFLOWS[workload].model.model_validate(values)


def legacy(state, workload: Workload, status: str, job_status: str) -> dict:
    """Store a record as the code before job state left it: no runtime."""
    values = record(workload).model_dump(mode="json")
    values[WORKFLOWS[workload].status] = status
    ensure_pending_identity(values, workload, state.config)
    current_job(values, workload)["status"] = job_status
    state.repository.processor(workload, "project").save(
        values[WORKFLOWS[workload].key], values
    )
    return values


@pytest.mark.parametrize("workload", list(Workload))
def test_pending_identity_is_durable_and_replayed(
    state, workload: Workload
) -> None:
    first = accepted(state, workload)
    second = state.repository.begin(workload, record(workload)).model_dump(
        mode="json"
    )
    assert attempt_id(first, workload)
    assert current_job(first, workload)["jobId"]
    assert attempt_id(second, workload) == attempt_id(first, workload)
    assert attempt_id(load(state, workload), workload) == attempt_id(
        first, workload
    )


@pytest.mark.parametrize("workload", list(Workload))
def test_current_claim_serializes_duplicate_queue_messages(
    state, workload: Workload
) -> None:
    message = accepted(state, workload)
    assert state.repository.claim(workload, message) is not None
    assert state.repository.claim(workload, message) is None


def test_concurrent_first_submissions_replay_one_pending_identity(
    state,
) -> None:
    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(
            executor.map(
                lambda _: state.repository.begin(
                    Workload.TRAINING, record(Workload.TRAINING)
                ),
                range(4),
            )
        )
    assert len({item.trainingJob.taskId for item in results}) == 1


def test_inference_submission_preserves_newer_prediction_history(
    state,
) -> None:
    metadata = state.repository.processor(Workload.INFERENCE, "project")
    incoming = record(Workload.INFERENCE)
    metadata.save("model", incoming.model_dump(mode="json"))
    history = [{"version": 1, "gpkgUrl": "https://example.test/edit.gpkg"}]
    metadata.save(
        "model", {"editedPredictions": history, "inferenceStatus": "Processed"}
    )

    state.repository.begin(Workload.INFERENCE, incoming)

    assert load(state, Workload.INFERENCE)["editedPredictions"] == history


@pytest.mark.parametrize("workload", list(Workload))
def test_new_request_replaces_stale_pending_identity(
    state, workload: Workload
) -> None:
    old = accepted(state, workload)
    old[WORKFLOWS[workload].status] = "Failed"
    state.repository.processor(workload, "project").save(
        old[WORKFLOWS[workload].key], old
    )

    new = state.repository.begin(
        workload, WORKFLOWS[workload].model.model_validate(old)
    ).model_dump(mode="json")

    assert attempt_id(new, workload) != attempt_id(old, workload)


@pytest.mark.parametrize("workload", list(Workload))
def test_new_record_does_not_trust_caller_task_identity(
    state, workload: Workload
) -> None:
    incoming = record(workload).model_dump(mode="json")
    ensure_pending_identity(incoming, workload, state.config)
    supplied = attempt_id(incoming, workload)

    saved = state.repository.begin(
        workload, WORKFLOWS[workload].model.model_validate(incoming)
    ).model_dump(mode="json")

    assert attempt_id(saved, workload) != supplied


@pytest.mark.parametrize("workload", [Workload.INFERENCE, Workload.ZIP])
def test_new_record_ignores_unidentified_job_history(
    state, workload: Workload
) -> None:
    incoming = record(workload).model_dump(mode="json")
    workflow = WORKFLOWS[workload]
    incoming[workflow.job] = [{"jobId": "supplied", "taskId": None}]
    incoming[workflow.current_task] = None

    saved = state.repository.begin(
        workload, workflow.model.model_validate(incoming)
    ).model_dump(mode="json")

    assert current_job(saved, workload)["jobId"] != "supplied"
    assert attempt_id(saved, workload)


@pytest.mark.parametrize("workload", [Workload.TRAINING, Workload.EMBEDDING])
def test_legacy_queued_retry_replaces_terminal_task_identity(
    state, workload: Workload
) -> None:
    old = legacy(state, workload, "Queued", "Failed")
    claimed = state.repository.claim(workload, old)

    assert claimed is not None
    assert attempt_id(claimed, workload) != attempt_id(old, workload)
    assert current_job(claimed, workload)["status"] == "Queued"


def test_legacy_batch_queued_identity_is_treated_as_unconfirmed(state) -> None:
    state.config.runner_type = "azure_batch"
    old = legacy(state, Workload.TRAINING, "Queued", "Queued")

    claimed = state.repository.claim(Workload.TRAINING, old)

    assert state.repository.turn(claimed, Workload.TRAINING).submission_pending


def test_legacy_batch_record_without_identity_can_start(state) -> None:
    state.config.runner_type = "azure_batch"
    old = record(Workload.TRAINING).model_dump(mode="json")
    state.repository.processor(Workload.TRAINING, "project").save("model", old)

    claimed = state.repository.claim(Workload.TRAINING, old)

    assert not state.repository.turn(
        claimed, Workload.TRAINING
    ).submission_pending
    assert state.repository.mark_submission_started(Workload.TRAINING, claimed)


def test_old_runtime_without_submission_marker_is_conservative(state) -> None:
    state.config.runner_type = "azure_batch"
    message = accepted(state)
    stored = load(state)
    stored[RUNTIME_KEY]["training"].pop("submission_pending")
    state.repository.processor(Workload.TRAINING, "project").mutate(
        "model", lambda _: stored
    )

    state.repository.begin(
        Workload.TRAINING, Model.model_validate(message), cancel=True
    )

    assert state.repository.turn(
        load(state), Workload.TRAINING
    ).submission_pending


def test_legacy_retry_with_stale_runtime_keeps_owed_cleanup(state) -> None:
    accepted(state)
    old = load(state)
    old["status"] = "Queued"
    old["trainingJob"]["status"] = "Failed"
    old[RUNTIME_KEY]["training"]["cleanup"] = [
        {"job_id": "job", "task_id": old["trainingJob"]["taskId"]}
    ]
    state.repository.processor(Workload.TRAINING, "project").save("model", old)

    claimed = state.repository.claim(Workload.TRAINING, old)

    assert attempt_id(claimed, Workload.TRAINING) != attempt_id(
        old, Workload.TRAINING
    )
    assert [
        item.task_id
        for item in state.repository.turn(claimed, Workload.TRAINING).cleanup
    ] == [old["trainingJob"]["taskId"]]


@pytest.mark.parametrize("workload", list(Workload))
def test_stale_runtime_updates_preserve_user_edits(
    state, workload: Workload
) -> None:
    message = accepted(state, workload)
    baseline = state.repository.claim(workload, message)
    metadata = state.repository.processor(workload, "project")
    metadata.save(
        message[WORKFLOWS[workload].key],
        {
            "name": "User's new name",
            "description": "New description",
            "batchSize": "11",
            "autoRunInference": False,
        },
    )
    output = output_for(baseline, workload, "InProgress")
    committed = state.repository.commit(workload, baseline, output, [])
    assert committed["name"] == "User's new name"
    assert committed["description"] == "New description"
    assert committed["batchSize"] == "11"
    assert committed[WORKFLOWS[workload].status] == "InProgress"


@pytest.mark.parametrize("terminal", ["Processed", "Failed", "Cancelled"])
def test_terminal_metadata_cannot_be_overwritten_by_a_late_poll(
    state, terminal: str
) -> None:
    message = accepted(state)
    baseline = state.repository.claim(Workload.TRAINING, message)
    state.repository.processor(Workload.TRAINING, "project").save(
        "model", {"status": terminal}
    )
    assert (
        state.repository.commit(
            Workload.TRAINING,
            baseline,
            output_for(baseline, Workload.TRAINING, "InProgress"),
            [],
        )
        is None
    )
    assert load(state)["status"] == terminal


@pytest.mark.parametrize("workload", list(Workload))
def test_cancellation_fences_inflight_submission_and_completion(
    state, workload: Workload
) -> None:
    message = accepted(state, workload)
    baseline = state.repository.claim(workload, message)
    state.repository.begin(
        workload,
        WORKFLOWS[workload].model.model_validate(message),
        cancel=True,
    )
    assert (
        state.repository.commit(
            workload, baseline, output_for(baseline, workload, "Processed"), []
        )
        is None
    )
    assert load(state, workload)[WORKFLOWS[workload].status] == "Cancelled"


def test_cancel_claim_cannot_publish_success(state) -> None:
    message = accepted(state)
    cancelled = state.repository.begin(
        Workload.TRAINING, Model.model_validate(message), cancel=True
    )
    baseline = state.repository.claim(
        Workload.TRAINING, cancelled.model_dump(mode="json")
    )
    with pytest.raises(ValueError, match="terminal"):
        state.repository.commit(
            Workload.TRAINING,
            baseline,
            output_for(baseline, Workload.TRAINING, "Processed"),
            [],
        )


@pytest.mark.parametrize("workload", list(Workload))
def test_rejected_submission_closes_its_pending_execution_record(
    state, workload: Workload
) -> None:
    message = accepted(state, workload)
    baseline = state.repository.claim(workload, message)
    assert current_job(baseline, workload)["status"] == "Queued"
    # Processors report a definite rejection through the aggregate status
    # only; the execution record begin() created is still pending.
    rejected = deepcopy(baseline)
    rejected[WORKFLOWS[workload].status] = "Failed"

    committed = state.repository.commit(
        workload,
        baseline,
        WORKFLOWS[workload].model.model_validate(rejected),
        [],
    )

    job = current_job(committed, workload)
    assert job["status"] == "Failed"
    assert job["completedDate"]
    retry = state.repository.begin(workload, record(workload))
    assert attempt_id(retry.model_dump(mode="json"), workload) != attempt_id(
        message, workload
    )


def test_old_attempt_and_old_cancel_cannot_touch_a_new_attempt(state) -> None:
    message = accepted(state)
    baseline = state.repository.claim(Workload.TRAINING, message)
    failed = output_for(baseline, Workload.TRAINING, "Failed")
    state.repository.processor(Workload.TRAINING, "project").save(
        "model", failed.model_dump(mode="json")
    )
    new = state.repository.begin(Workload.TRAINING, failed)
    assert new.trainingJob.taskId != message["trainingJob"]["taskId"]
    assert state.repository.claim(Workload.TRAINING, message) is None
    assert (
        state.repository.commit(
            Workload.TRAINING,
            baseline,
            output_for(baseline, Workload.TRAINING, "Processed"),
            [],
        )
        is None
    )
    with pytest.raises(ValueError, match="older execution"):
        state.repository.begin(
            Workload.TRAINING, Model.model_validate(message), cancel=True
        )
    assert load(state)["trainingJob"]["taskId"] == new.trainingJob.taskId


def test_expired_claim_recovers_after_restart_and_fences_old_worker(
    state,
) -> None:
    message = accepted(state)
    old = state.repository.claim(Workload.TRAINING, message)
    state.now.value += 301
    restarted = JobStateRepository(state.config, clock=lambda: state.now.value)
    new = restarted.claim(Workload.TRAINING, message)
    assert new is not None
    assert (
        state.repository.commit(
            Workload.TRAINING,
            old,
            output_for(old, Workload.TRAINING, "Processed"),
            [],
        )
        is None
    )
    assert (
        restarted.commit(
            Workload.TRAINING,
            new,
            output_for(new, Workload.TRAINING, "InProgress"),
            [],
        )["status"]
        == "InProgress"
    )


def test_lost_queue_send_leaves_a_recoverable_pending_record(
    state, mocker
) -> None:
    mocker.patch(
        "hastegeo.core.processors.job_state.JobStateRepository",
        return_value=state.repository,
    )
    queue = mocker.Mock()
    queue.put_message.side_effect = OSError("queue unavailable")
    with pytest.raises(OSError):
        persist_and_enqueue(
            record(Workload.TRAINING), Workload.TRAINING, state.config, queue
        )
    assert load(state)["trainingJob"]["taskId"]
    assert state.repository.reconcile_queues() == 1
    assert state.queue.call_args.args[0] == Workload.TRAINING


def test_first_queue_send_observes_already_persisted_identity(
    state, mocker
) -> None:
    mocker.patch(
        "hastegeo.core.processors.job_state.JobStateRepository",
        return_value=state.repository,
    )
    queue = mocker.Mock()

    def check_persistence(body: str, **kwargs) -> None:
        message = json.loads(body)
        assert message["trainingJob"] == load(state)["trainingJob"]
        assert message["status"] == load(state)["status"] == "Queued"

    queue.put_message.side_effect = check_persistence
    saved = persist_and_enqueue(
        record(Workload.TRAINING), Workload.TRAINING, state.config, queue
    )
    assert saved.trainingJob.taskId
    queue.put_message.assert_called_once()


def test_reconciliation_scans_partitioned_metadata_and_skips_active_claims(
    state,
) -> None:
    message = accepted(state)
    state.repository.claim(Workload.TRAINING, message)
    assert state.repository.reconcile_queues() == 0
    state.now.value += 301
    assert state.repository.reconcile_queues() == 1


def test_recovery_attempts_every_record_before_reporting_failures(
    state,
) -> None:
    accepted(state, Workload.IMAGERY)
    accepted(state, Workload.TRAINING)
    state.now.value += 301
    state.queue.side_effect = [
        ValueError("Queued record exceeds the queue message limit"),
        None,
    ]

    with pytest.raises(RuntimeError, match="1 item"):
        state.repository.reconcile_queues()

    assert {call.args[0] for call in state.queue.call_args_list} == {
        Workload.IMAGERY,
        Workload.TRAINING,
    }
    state.queue.side_effect = None
    assert state.repository.reconcile_queues() == 2


def test_recovery_reads_each_metadata_type_once_per_run(state, mocker) -> None:
    accepted(state, Workload.IMAGERY)
    accepted(state, Workload.TRAINING)
    state.now.value += 301
    original = MetadataProcessor.load_all
    load_all = mocker.patch.object(
        MetadataProcessor, "load_all", autospec=True, side_effect=original
    )

    assert state.repository.reconcile_queues() == 2

    scanned = [call.args[0].data_type for call in load_all.call_args_list]
    metadata_types = state.config.get_metadata_types()
    assert sorted(scanned) == sorted(
        {
            getattr(metadata_types, workflow.metadata_type).value
            for workflow in WORKFLOWS.values()
        }
    )
    assert {call.args[0] for call in state.queue.call_args_list} == {
        Workload.IMAGERY,
        Workload.TRAINING,
    }


def test_failed_metadata_scan_is_reported_once_for_its_workloads(
    state, mocker
) -> None:
    accepted(state, Workload.IMAGERY)
    state.now.value += 301
    model_type = state.config.get_metadata_types().MODEL.value
    original = MetadataProcessor.load_all

    def load_all(processor: MetadataProcessor, *args, **kwargs):
        if processor.data_type == model_type:
            raise OSError("metadata store unavailable")
        return original(processor, *args, **kwargs)

    mocker.patch.object(
        MetadataProcessor, "load_all", autospec=True, side_effect=load_all
    )

    with pytest.raises(RuntimeError, match="1 item"):
        state.repository.reconcile_queues()

    state.queue.assert_called_once()
    assert state.queue.call_args.args[0] == Workload.IMAGERY


def test_poison_delivery_does_not_fail_live_compute_or_a_newer_attempt(
    state,
) -> None:
    message = accepted(state)
    baseline = state.repository.claim(Workload.TRAINING, message)
    state.repository.mark_delivery_interrupted(Workload.TRAINING, message)
    assert load(state)["status"] == "Queued"
    assert (
        state.repository.commit(
            Workload.TRAINING,
            baseline,
            output_for(baseline, Workload.TRAINING, "InProgress"),
            [],
        )["status"]
        == "InProgress"
    )
    stale = deepcopy(message)
    stale["trainingJob"]["taskId"] = "old-task"
    before = load(state)
    state.repository.mark_delivery_interrupted(Workload.TRAINING, stale)
    assert load(state) == before


def test_poison_delivery_keeps_an_error_backoff(state) -> None:
    message = accepted(state)
    baseline = state.repository.claim(Workload.TRAINING, message)
    released = state.repository.release(Workload.TRAINING, baseline)
    # A lost delivery after a healthy turn is recovered right away...
    state.repository.mark_delivery_interrupted(Workload.TRAINING, released)
    assert state.repository.reconcile_queues() == 1

    baseline = state.repository.claim(Workload.TRAINING, message)
    state.repository.release(
        Workload.TRAINING, baseline, OSError("storage unavailable")
    )
    backoff = state.repository.turn(load(state), Workload.TRAINING).next_poll
    assert backoff > state.now.value
    # ...but not ahead of the backoff that a failing turn recorded.
    state.repository.mark_delivery_interrupted(Workload.TRAINING, message)
    turn = state.repository.turn(load(state), Workload.TRAINING)
    assert turn.next_poll == backoff
    assert state.repository.reconcile_queues() == 0
    state.now.value = backoff
    assert state.repository.reconcile_queues() == 1


def test_deleted_record_is_not_recreated_by_a_late_queue_write(state) -> None:
    message = accepted(state)
    baseline = state.repository.claim(Workload.TRAINING, message)
    state.repository.processor(Workload.TRAINING, "project").delete("model")
    assert (
        state.repository.commit(
            Workload.TRAINING,
            baseline,
            output_for(baseline, Workload.TRAINING, "Processed"),
            [],
        )
        is None
    )
    with pytest.raises(FileNotFoundError):
        load(state)


def test_legacy_pending_record_gets_identity_before_processor_runs(
    state,
) -> None:
    message = record(Workload.TRAINING).model_dump(mode="json")
    state.repository.processor(Workload.TRAINING, "project").save(
        "model", message
    )
    claimed = state.repository.claim(Workload.TRAINING, message)
    assert claimed["trainingJob"]["taskId"]
    assert claimed["trainingJob"] == load(state)["trainingJob"]


def test_follow_on_request_is_idempotent_even_after_child_completion(
    state,
) -> None:
    message = accepted(state)
    model = Model.model_validate(message)
    model.status = "Processed"
    state.repository.processor(Workload.TRAINING, "project").save(
        "model", {"status": "Processed"}
    )
    first = state.repository.begin(
        Workload.INFERENCE, model, request_id="parent:inference"
    )
    finished = first.model_dump(mode="json")
    finished["inferenceStatus"] = "Processed"
    current_job(finished, Workload.INFERENCE)["status"] = "Processed"
    state.repository.processor(Workload.INFERENCE, "project").save(
        "model", finished
    )
    second = state.repository.begin(
        Workload.INFERENCE,
        Model.model_validate(finished),
        request_id="parent:inference",
    )
    assert second.currentInferenceTaskId == first.currentInferenceTaskId
    assert len(second.inferenceJobs) == 1
    assert (
        load(state)[RUNTIME_KEY]["inference"]["request_id"]
        == "parent:inference"
    )


@pytest.mark.parametrize("workload", [Workload.INFERENCE, Workload.ZIP])
def test_older_follow_on_request_is_not_replayed_after_a_newer_child(
    state, workload: Workload
) -> None:
    workflow = WORKFLOWS[workload]
    first = state.repository.begin(
        workload, record(workload), request_id="first-parent"
    ).model_dump(mode="json")
    first[workflow.status] = "Processed"
    current_job(first, workload)["status"] = "Processed"
    metadata = state.repository.processor(workload, "project")
    metadata.save("model", first)
    second = state.repository.begin(
        workload,
        workflow.model.model_validate(first),
        request_id="second-parent",
    ).model_dump(mode="json")
    active_replay = state.repository.begin(
        workload,
        workflow.model.model_validate(second),
        request_id="first-parent",
    ).model_dump(mode="json")
    assert attempt_id(active_replay, workload) == attempt_id(second, workload)
    second[workflow.status] = "Processed"
    current_job(second, workload)["status"] = "Processed"
    metadata.save("model", second)

    replay = state.repository.begin(
        workload,
        workflow.model.model_validate(second),
        request_id="first-parent",
    ).model_dump(mode="json")

    assert attempt_id(replay, workload) == attempt_id(second, workload)
    assert len(replay[workflow.job]) == 2


def test_batch_queue_recovery_respects_the_persisted_backend(state) -> None:
    state.config.runner_type = "azure_batch"
    accepted(state)
    assert state.repository.reconcile_queues() == 1
    state.config.runner_type = "local"
    assert state.repository.reconcile_queues() == 0


@pytest.mark.parametrize("workload", list(Workload))
@pytest.mark.parametrize(
    "status, job_status",
    [
        ("Queued", "Queued"),
        ("InProgress", "InProgress"),
        ("Cancelled", "InProgress"),
    ],
)
def test_recovery_leaves_records_written_before_the_upgrade(
    state, workload: Workload, status: str, job_status: str
) -> None:
    values = legacy(state, workload, status, job_status)
    assert state.repository.needs_processing(values, workload)
    state.now.value += 3600
    assert state.repository.reconcile_queues() == 0
    state.queue.assert_not_called()


def test_legacy_record_is_recoverable_once_its_message_is_claimed(
    state,
) -> None:
    values = legacy(state, Workload.TRAINING, "InProgress", "InProgress")
    assert state.repository.claim(Workload.TRAINING, values) is not None
    # The worker is lost; its expired claim is recovered like any other.
    state.now.value += 301
    assert state.repository.reconcile_queues() == 1


@pytest.mark.parametrize(
    "workload", [item for item in Workload if item != Workload.IMAGERY]
)
def test_legacy_poison_messages_do_not_revive_the_record(
    state, workload: Workload
) -> None:
    values = legacy(state, workload, "InProgress", "InProgress")
    before = load(state, workload)
    state.repository.mark_delivery_interrupted(workload, values)
    assert load(state, workload) == before
    state.now.value += 3600
    assert state.repository.reconcile_queues() == 0


def test_legacy_poisoned_image_layer_fails_as_it_did_before(state) -> None:
    values = legacy(state, Workload.IMAGERY, "InProgress", "InProgress")
    state.repository.mark_delivery_interrupted(Workload.IMAGERY, values)
    current = load(state, Workload.IMAGERY)
    assert current["status"] == "Failed"
    assert current["preprocessJob"]["status"] == "Failed"
    assert current["preprocessJob"]["completedDate"]
    assert "repeated delivery failures" in current["statusMessage"]
    assert RUNTIME_KEY not in current
    state.now.value += 3600
    assert state.repository.reconcile_queues() == 0


def older_build_attempt(state, status: str) -> dict:
    """Store a newer execution started by an older build over our runtime.

    The older build keeps the unknown runtime field when it saves, so the
    stored turn still names the execution it replaced.
    """
    message = accepted(state)
    state.repository.release(
        Workload.TRAINING, state.repository.claim(Workload.TRAINING, message)
    )
    stored = load(state)
    runtime = stored[RUNTIME_KEY]["training"]
    runtime["actions"] = {"zip": f"training:{runtime['attempt']}:zip"}
    runtime["cleanup"] = [{"job_id": "job", "task_id": runtime["attempt"]}]
    stored["status"] = status
    stored["trainingJob"]["taskId"] = "older-build-task"
    stored["trainingJob"]["status"] = status
    state.repository.processor(Workload.TRAINING, "project").save(
        "model", stored
    )
    return stored


def test_runtime_left_for_an_older_attempt_does_not_fence_the_current(
    state,
) -> None:
    stored = older_build_attempt(state, "InProgress")
    replaced = stored[RUNTIME_KEY]["training"]["attempt"]

    claimed = state.repository.claim(Workload.TRAINING, stored)

    assert claimed is not None
    turn = state.repository.turn(claimed, Workload.TRAINING)
    assert turn.attempt == "older-build-task"
    assert turn.actions == {}
    assert [item.task_id for item in turn.cleanup] == [replaced]
    committed = state.repository.commit(
        Workload.TRAINING,
        claimed,
        output_for(claimed, Workload.TRAINING, "Processed"),
        [],
    )
    assert committed is not None
    assert committed["status"] == "Processed"
    assert [
        item.task_id
        for item in state.repository.turn(committed, Workload.TRAINING).cleanup
    ] == [replaced]


def test_follow_ons_left_for_an_older_attempt_are_not_replayed(state) -> None:
    older_build_attempt(state, "Processed")
    current = load(state)
    turn = state.repository.turn(current, Workload.TRAINING)
    assert turn.actions == {}
    # Only the cleanup owed for the replaced execution is still pending.
    assert state.repository.needs_processing(current, Workload.TRAINING)
    stored = load(state)
    stored[RUNTIME_KEY]["training"]["cleanup"] = []
    state.repository.processor(Workload.TRAINING, "project").save(
        "model", stored
    )
    assert not state.repository.needs_processing(
        load(state), Workload.TRAINING
    )
    state.now.value += 3600
    assert state.repository.reconcile_queues() == 0


def test_distinct_follow_on_request_waits_for_existing_execution(
    state,
) -> None:
    first = state.repository.begin(
        Workload.ZIP, record(Workload.ZIP), request_id="first-parent:zip"
    )
    with pytest.raises(RuntimeError, match="must wait"):
        state.repository.begin(
            Workload.ZIP, first, request_id="second-parent:zip"
        )
    assert (
        state.repository.turn(
            load(state, Workload.ZIP), Workload.ZIP
        ).request_id
        == "first-parent:zip"
    )


def test_renewed_claim_can_publish_after_original_deadline(state) -> None:
    message = accepted(state)
    baseline = state.repository.claim(Workload.TRAINING, message)
    state.now.value += 250
    assert state.repository.renew_claim(Workload.TRAINING, baseline)
    state.now.value += 100
    assert (
        state.repository.commit(
            Workload.TRAINING,
            baseline,
            output_for(baseline, Workload.TRAINING, "InProgress"),
            [],
        )["status"]
        == "InProgress"
    )


def test_old_claim_cannot_renew_after_cancellation(state) -> None:
    message = accepted(state)
    baseline = state.repository.claim(Workload.TRAINING, message)
    state.repository.begin(
        Workload.TRAINING, Model.model_validate(message), cancel=True
    )
    assert not state.repository.renew_claim(Workload.TRAINING, baseline)
