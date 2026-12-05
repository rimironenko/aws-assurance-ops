from __future__ import annotations

from typing import Any

import boto3
import pytest
from botocore.stub import Stubber

from assurance_ops.client import Assurance, EnvironmentLookupError, _resolve_environment
from assurance_ops.models import ControlKey, Framework

from .conftest import ENVIRONMENT_ARN

CIS = Framework("AWS:CIS-AWS-Benchmark", "3.0", "SCHEDULED")
SCOPE = {"framework": CIS.name, "frameworkVersion": CIS.version}


def _environment(name: str, ident: str) -> dict[str, str]:
    return {
        "environmentId": ident,
        "environmentName": name,
        "environmentArn": f"arn:aws:assurance:us-east-1:111122223333:environment/{ident}",
        "status": "CREATED",
    }


def _unstubbed_client() -> Any:
    return boto3.client(
        "assurance", region_name="us-east-1", aws_access_key_id="testing", aws_secret_access_key="testing"
    )


def test_controls_are_listed_per_control_group(stubbed: tuple[Assurance, Stubber]) -> None:
    assurance, stubber = stubbed
    stubber.add_response(
        "list_control_groups",
        {"controlGroups": [{"type": "MANAGED", "controlId": "group-1", "title": "Storage"}]},
        {"environmentArn": ENVIRONMENT_ARN, **SCOPE},
    )
    stubber.add_response(
        "list_controls",
        {
            "controls": [
                {"type": "MANAGED", "controlId": "2.1.1", "title": "S3", "workflowType": "automated-scan"},
                {"type": "MANAGED", "title": "no identifier"},
            ]
        },
        {"environmentArn": ENVIRONMENT_ARN, "controlGroupId": "group-1", **SCOPE},
    )

    controls = list(assurance.controls(CIS))

    assert [c.key for c in controls] == [ControlKey(CIS.name, CIS.version, "2.1.1")]
    assert controls[0].workflow == "automated-scan"


def test_enabled_frameworks_ignores_other_projects(stubbed: tuple[Assurance, Stubber]) -> None:
    assurance, stubber = stubbed
    stubber.add_response(
        "list_enabled_frameworks",
        {
            "enabledFrameworks": [
                {**SCOPE, "project": "payments", "assessmentMode": "CONTINUOUS"},
                {**SCOPE, "project": "other"},
            ]
        },
        {"environmentArn": ENVIRONMENT_ARN, "project": "payments"},
    )

    assert assurance.enabled_frameworks("payments") == [Framework(CIS.name, CIS.version, "CONTINUOUS")]


def test_control_state_maps_requirements(stubbed: tuple[Assurance, Stubber]) -> None:
    assurance, stubber = stubbed
    key = ControlKey(CIS.name, CIS.version, "2.1.1")
    stubber.add_response(
        "get_control_status",
        {
            "controlId": "2.1.1",
            "status": "NEEDS_ATTENTION",
            "outcomePercentage": 50.0,
            "applicableRequirementCount": 2,
            "excludedRequirementCount": 0,
            "lastAssessmentId": "a-1",
            "lastAssessmentStatus": "NEEDS_ATTENTION",
            "requirementStatuses": [
                {"requirementId": "r1", "description": "d", "status": "met"},
                {"requirementId": "r2", "description": "d", "status": "not_met"},
            ],
        },
        {"environmentArn": ENVIRONMENT_ARN, "project": "payments", **key.params()},
    )

    state = assurance.control_state("payments", key)

    assert state.percentage == 50.0
    assert state.assessment_id == "a-1"
    assert state.requirements == {"r1": "met", "r2": "not_met"}


def test_environment_arn_is_used_as_given() -> None:
    assert _resolve_environment(None, ENVIRONMENT_ARN) == ENVIRONMENT_ARN


@pytest.mark.parametrize("wanted", ["env-b", "beta"])
def test_environment_found_by_id_or_name(wanted: str) -> None:
    client = _unstubbed_client()
    with Stubber(client) as stubber:
        stubber.add_response(
            "list_environments",
            {"environments": [_environment("alpha", "env-a"), _environment("beta", "env-b")]},
        )
        assert _resolve_environment(client, wanted).endswith("environment/env-b")


def test_single_environment_is_the_default() -> None:
    client = _unstubbed_client()
    with Stubber(client) as stubber:
        stubber.add_response("list_environments", {"environments": [_environment("alpha", "env-a")]})
        assert _resolve_environment(client, None).endswith("environment/env-a")


def test_several_environments_need_a_choice() -> None:
    client = _unstubbed_client()
    with Stubber(client) as stubber:
        stubber.add_response(
            "list_environments",
            {"environments": [_environment("alpha", "env-a"), _environment("beta", "env-b")]},
        )
        with pytest.raises(EnvironmentLookupError, match="alpha, beta"):
            _resolve_environment(client, None)


def test_control_in_two_groups_is_listed_once_and_pages_are_followed(
    stubbed: tuple[Assurance, Stubber],
) -> None:
    assurance, stubber = stubbed
    base = {"environmentArn": ENVIRONMENT_ARN, **SCOPE}
    control = {"type": "MANAGED", "controlId": "2.1.1", "title": "S3"}

    def groups(ident: str, token: str | None = None) -> dict[str, Any]:
        page: dict[str, Any] = {"controlGroups": [{"type": "MANAGED", "title": "Group", "controlId": ident}]}
        if token:
            page["nextToken"] = token
        return page

    # Pages are fetched lazily, so the first group's controls are read before the second page.
    stubber.add_response("list_control_groups", groups("g-1", "more"), base)
    stubber.add_response("list_controls", {"controls": [control]}, {**base, "controlGroupId": "g-1"})
    stubber.add_response("list_control_groups", groups("g-2"), {**base, "nextToken": "more"})
    stubber.add_response("list_controls", {"controls": [control]}, {**base, "controlGroupId": "g-2"})

    assert [c.key.control_id for c in assurance.controls(CIS)] == ["2.1.1"]


def test_an_environment_arn_sets_the_region() -> None:
    session = boto3.Session(
        region_name="eu-west-1", aws_access_key_id="testing", aws_secret_access_key="testing"
    )
    assurance = Assurance.connect(session, ENVIRONMENT_ARN)
    assert assurance._client.meta.region_name == "us-east-1"
    assert assurance.environment_arn == ENVIRONMENT_ARN
