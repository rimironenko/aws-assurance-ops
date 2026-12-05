from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import boto3
import pytest
from botocore.stub import Stubber

from assurance_ops.client import Assurance

ENVIRONMENT_ARN = "arn:aws:assurance:us-east-1:111122223333:environment/env-1234"


def _client(service: str) -> Any:
    return boto3.client(
        service,
        region_name="us-east-1",
        aws_access_key_id="testing",
        aws_secret_access_key="testing",
    )


@pytest.fixture
def stubbed() -> Iterator[tuple[Assurance, Stubber]]:
    client = _client("assurance")
    with Stubber(client) as stubber:
        yield Assurance(client, ENVIRONMENT_ARN), stubber
        stubber.assert_no_pending_responses()


@pytest.fixture
def cost_explorer() -> Iterator[tuple[Any, Stubber]]:
    client = _client("ce")
    with Stubber(client) as stubber:
        yield client, stubber
        stubber.assert_no_pending_responses()


@pytest.fixture
def eventbridge() -> Iterator[tuple[Any, Stubber]]:
    client = _client("events")
    with Stubber(client) as stubber:
        yield client, stubber
        stubber.assert_no_pending_responses()
