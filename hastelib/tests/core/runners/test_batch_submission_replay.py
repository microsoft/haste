# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License.

import pytest
from azure.batch.models import BatchErrorException
from hastegeo.core.runners.azure_batch import AzureBatchJob, AzureBatchRunner

from hastelib.tests.core.runners.test_azure_batch_node_errors import (
    _batch_error,
)


@pytest.fixture
def runner(mocker) -> AzureBatchRunner:
    mocker.patch(
        "requests.sessions.Session.request",
        side_effect=AssertionError("Unit test attempted network access"),
    )
    instance = AzureBatchRunner.__new__(AzureBatchRunner)
    instance.batch_cluster = mocker.Mock()
    instance.logger = mocker.Mock()
    instance.candidate_pool_ids = ["pool-a", "pool-b"]
    instance.manage_pools = False
    instance.batch_config = {
        "docker_image": "image",
        "command": "run",
        "arguments": "",
        "output_container_url": "https://account.blob.core.windows.net/data",
        "docker_container_work_dir": "/app",
        "account_name": "account",
        "batch_url": "https://batch.example.invalid",
        "task_retention_time": 30,
    }
    instance.batch_cluster.create_job.side_effect = lambda job_id: job_id
    instance.batch_cluster.select_pool.return_value = "pool-a"
    return instance


def test_replay_recovers_an_existing_task_before_rerouting(runner) -> None:
    def lookup(job_id: str, task_id: str) -> object:
        if job_id == "training-pool-b":
            return object()
        raise _batch_error("TaskNotFound", 404)

    runner.batch_cluster.batch_client.task.get.side_effect = lookup
    assert runner.add_task("training", "task") == ("training-pool-b", "task")
    runner.batch_cluster.select_pool.assert_not_called()
    runner.batch_cluster.add_task.assert_not_called()


def test_missing_task_still_uses_existing_capacity_routing(runner) -> None:
    runner.batch_cluster.batch_client.task.get.side_effect = _batch_error(
        "JobNotFound", 404
    )
    assert runner.add_task("training", "task") == ("training-pool-a", "task")
    runner.batch_cluster.select_pool.assert_called_once_with(
        ["pool-a", "pool-b"]
    )
    runner.batch_cluster.add_task.assert_called_once()


def test_task_exists_race_replays_the_same_batch_identity(runner) -> None:
    runner.batch_cluster.batch_client.task.get.side_effect = [
        _batch_error("TaskNotFound", 404),
        _batch_error("TaskNotFound", 404),
        _batch_error("TaskNotFound", 404),
        _batch_error("TaskNotFound", 404),
        _batch_error("TaskNotFound", 404),
        object(),
    ]
    runner.batch_cluster.add_task.side_effect = _batch_error("TaskExists", 409)
    assert runner.add_task("training", "task") == ("training-pool-a", "task")
    runner.batch_cluster.batch_client.task.get.assert_called_with(
        "training-pool-a", "task"
    )


def test_batch_lookup_failure_is_not_treated_as_missing_work(runner) -> None:
    runner.batch_cluster.batch_client.task.get.side_effect = _batch_error(
        "AuthorizationFailure", 403
    )
    with pytest.raises(BatchErrorException):
        runner.add_task("training", "task")
    runner.batch_cluster.select_pool.assert_not_called()
    runner.batch_cluster.add_task.assert_not_called()


def test_submission_lookup_finds_all_routed_tasks(runner) -> None:
    def lookup(job_id: str, task_id: str) -> object:
        if job_id in {"training-pool-a", "training-pool-b"}:
            return object()
        raise _batch_error("TaskNotFound", 404)

    runner.batch_cluster.batch_client.task.get.side_effect = lookup
    assert runner.find_submission_jobs("training", "task") == [
        "training-pool-a",
        "training-pool-b",
    ]


@pytest.mark.parametrize(
    "pools,existing",
    [(["pool-a"], "pool-a"), (["pool-a", "pool-b"], "pool-b")],
)
def test_submission_lookup_finds_rebinding_fallback(
    runner, pools: list[str], existing: str
) -> None:
    runner.candidate_pool_ids = pools

    def lookup(job_id: str, task_id: str) -> object:
        if job_id == existing:
            return object()
        raise _batch_error("TaskNotFound", 404)

    runner.batch_cluster.batch_client.task.get.side_effect = lookup
    assert existing in runner.find_submission_jobs("training", "task")


def test_submission_marker_runs_immediately_before_task_add(mocker) -> None:
    job = AzureBatchJob.__new__(AzureBatchJob)
    job.batch_client = mocker.Mock()
    job._maybe_sas = mocker.Mock(return_value="https://example.test/data")
    job._blob_identity = mocker.Mock(return_value=None)
    events = []
    job.batch_client.task.add.side_effect = lambda *args: events.append("add")

    job.add_task(
        job_id="job",
        task_id="task",
        image_name="image",
        command="run",
        arguments=[],
        output_container_url="https://example.test/data",
        before_submit=lambda: events.append("mark"),
    )

    assert events == ["mark", "add"]


def test_preflight_failure_does_not_mark_submission_started(mocker) -> None:
    job = AzureBatchJob.__new__(AzureBatchJob)
    job.batch_client = mocker.Mock()
    job._maybe_sas = mocker.Mock(side_effect=TimeoutError("preflight"))
    job._blob_identity = mocker.Mock(return_value=None)
    before_submit = mocker.Mock()

    with pytest.raises(TimeoutError):
        job.add_task(
            job_id="job",
            task_id="task",
            image_name="image",
            command="run",
            arguments=[],
            output_container_url="https://example.test/data",
            before_submit=before_submit,
        )

    before_submit.assert_not_called()
    job.batch_client.task.add.assert_not_called()
