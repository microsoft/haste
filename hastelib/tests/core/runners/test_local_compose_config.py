# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License.

from pathlib import Path

import yaml


def test_compose_api_and_queue_use_the_same_local_runner() -> None:
    root = Path(__file__).resolve().parents[4]
    compose = yaml.safe_load(
        (root / "docker" / "docker-compose.yml").read_text(encoding="utf-8")
    )
    services = compose["services"]
    assert services["hastefuncapi"]["environment"]["RUNNER_TYPE"] == "local"
    assert services["hastefuncqueues"]["environment"]["RUNNER_TYPE"] == "local"
