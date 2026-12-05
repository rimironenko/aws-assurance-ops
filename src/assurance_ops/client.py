"""Read-only access to one AWS Assurance environment."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import boto3
from botocore.config import Config

from assurance_ops.models import ControlKey, ControlState, Framework

FAILED_STATUSES = ("ERROR", "USER_ERROR")
TERMINAL_STATUSES = ("NEEDS_ATTENTION", "FINISHED", "NOT_APPLICABLE", *FAILED_STATUSES)
# Runs that are charged. A NOT_APPLICABLE run evaluates nothing and is still billed one APU.
# Failed runs are assumed to be free; none failed in testing.
BILLED_STATUSES = ("NEEDS_ATTENTION", "FINISHED", "NOT_APPLICABLE")

_CONFIG = Config(retries={"mode": "adaptive", "max_attempts": 8}, user_agent_extra="assurance-ops")


class EnvironmentLookupError(Exception):
    """The environment could not be chosen from what the caller gave us."""


@dataclass(frozen=True)
class Control:
    key: ControlKey
    title: str
    workflow: str


class Assurance:
    def __init__(self, client: Any, environment_arn: str) -> None:
        self._client = client
        self.environment_arn = environment_arn

    @property
    def environment_id(self) -> str:
        return self.environment_arn.rsplit("/", 1)[-1]

    @classmethod
    def connect(cls, session: boto3.Session, environment: str | None = None) -> Assurance:
        # An ARN names its Region, which may differ from the session's.
        region = environment.split(":")[3] if environment and environment.startswith("arn:") else None
        client = session.client("assurance", region_name=region, config=_CONFIG)
        return cls(client, _resolve_environment(client, environment))

    def _pages(self, operation: str, key: str, **params: Any) -> Iterator[dict[str, Any]]:
        paginator = self._client.get_paginator(operation)
        for page in paginator.paginate(environmentArn=self.environment_arn, **params):
            yield from page.get(key, [])

    def projects(self) -> list[str]:
        return [p["project"] for p in self._pages("list_projects", "projects")]

    def enabled_frameworks(self, project: str) -> list[Framework]:
        found = []
        for item in self._pages("list_enabled_frameworks", "enabledFrameworks", project=project):
            # The service can return entries for other projects on a filtered page.
            if item.get("project", project) != project:
                continue
            if "framework" not in item or "frameworkVersion" not in item:
                continue
            found.append(
                Framework(
                    item["framework"], item["frameworkVersion"], item.get("assessmentMode", "SCHEDULED")
                )
            )
        return found

    def controls(self, framework: Framework) -> Iterator[Control]:
        scope = {"framework": framework.name, "frameworkVersion": framework.version}
        seen = set()
        for group in self._pages("list_control_groups", "controlGroups", **scope):
            # A control group's identifier is returned in a field named controlId.
            for item in self._pages("list_controls", "controls", controlGroupId=group["controlId"], **scope):
                control_id = item.get("controlId")
                if control_id is None or control_id in seen:
                    continue
                seen.add(control_id)
                yield Control(
                    key=ControlKey(framework.name, framework.version, control_id),
                    title=item.get("title", ""),
                    workflow=item.get("workflowType", ""),
                )

    def control_status(self, project: str, key: ControlKey) -> dict[str, Any]:
        response: dict[str, Any] = self._client.get_control_status(
            environmentArn=self.environment_arn, project=project, **key.params()
        )
        response.pop("ResponseMetadata", None)
        return response

    def control_state(self, project: str, key: ControlKey) -> ControlState:
        return ControlState.from_response(self.control_status(project, key))

    def control_resource_count(self, project: str, key: ControlKey) -> int:
        return sum(
            1 for _ in self._pages("list_control_resources", "resources", project=project, **key.params())
        )

    def assessment(self, project: str, key: ControlKey, assessment_id: str) -> dict[str, Any]:
        response: dict[str, Any] = self._client.get_assessment(
            environmentArn=self.environment_arn,
            project=project,
            assessmentId=assessment_id,
            **key.params(),
        )
        response.pop("ResponseMetadata", None)
        return response

    def assessments_since(self, project: str, key: ControlKey, since: datetime) -> int:
        """Count billed runs of one control created at or after `since`.

        ListAssessments cannot filter or sort by time, so every page is read.
        """
        filters = [
            {"name": "framework", "values": [key.framework]},
            {"name": "framework-version", "values": [key.version]},
            {"name": "control-id", "values": [key.control_id]},
            {"name": "status", "values": list(BILLED_STATUSES)},
        ]
        runs = self._pages("list_assessments", "assessments", project=project, filters=filters)
        return sum(1 for run in runs if run["createdAt"] >= since)

    def journal(self, project: str, key: ControlKey, assessment_id: str) -> list[dict[str, Any]]:
        return list(
            self._pages(
                "list_assessment_journal_records",
                "records",
                project=project,
                assessmentId=assessment_id,
                **key.params(),
            )
        )

    def annotations(self, project: str, key: ControlKey, assessment_id: str) -> list[dict[str, Any]]:
        return list(
            self._pages(
                "list_assessment_annotations",
                "annotations",
                project=project,
                assessmentId=assessment_id,
                **key.params(),
            )
        )

    def evidence_for_control(self, project: str, key: ControlKey) -> list[dict[str, Any]]:
        filters = [
            {"name": "framework", "values": [key.framework]},
            {"name": "framework-version", "values": [key.version]},
            {"name": "control-id", "values": [key.control_id]},
            {"name": "purpose", "values": ["CONTROL_EVIDENCE"]},
        ]
        return list(self._pages("list_evidence", "evidence", project=project, filters=filters))

    def evidence(self, project: str, evidence_id: str, version: int | None = None) -> dict[str, Any]:
        response: dict[str, Any] = self._client.get_evidence(
            **self._evidence_params(project, evidence_id, version)
        )
        response.pop("ResponseMetadata", None)
        return response

    def evidence_content(
        self, project: str, evidence_id: str, version: int | None = None
    ) -> tuple[bytes, str]:
        response = self._client.get_evidence_content(**self._evidence_params(project, evidence_id, version))
        return response["content"], response["contentType"]

    def _evidence_params(self, project: str, evidence_id: str, version: int | None) -> dict[str, Any]:
        params: dict[str, Any] = {
            "environmentArn": self.environment_arn,
            "project": project,
            "evidenceId": evidence_id,
        }
        if version is not None:
            params["evidenceVersion"] = version
        return params


def _resolve_environment(client: Any, wanted: str | None) -> str:
    if wanted and wanted.startswith("arn:"):
        return wanted
    environments = []
    for page in client.get_paginator("list_environments").paginate():
        environments.extend(page["environments"])
    if wanted:
        for env in environments:
            if wanted in (env["environmentId"], env["environmentName"]):
                return str(env["environmentArn"])
        raise EnvironmentLookupError(f"no environment with ID or name {wanted!r} in this Region")
    if len(environments) == 1:
        return str(environments[0]["environmentArn"])
    if not environments:
        raise EnvironmentLookupError("no AWS Assurance environment in this account and Region")
    names = ", ".join(sorted(env["environmentName"] for env in environments))
    raise EnvironmentLookupError(f"several environments found ({names}); pass --environment")
