from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class Framework:
    name: str
    version: str
    mode: str


@dataclass(frozen=True)
class ControlKey:
    framework: str
    version: str
    control_id: str

    def params(self) -> dict[str, str]:
        return {
            "framework": self.framework,
            "frameworkVersion": self.version,
            "controlId": self.control_id,
        }


@dataclass
class ControlState:
    status: str
    percentage: float | None = None
    assessment_id: str | None = None
    assessment_status: str | None = None
    requirements: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_response(cls, response: dict[str, Any]) -> ControlState:
        """Build from a GetControlStatus response."""
        return cls(
            status=response["status"],
            percentage=response.get("outcomePercentage"),
            assessment_id=response.get("lastAssessmentId"),
            assessment_status=response.get("lastAssessmentStatus"),
            requirements={
                item["requirementId"]: item["status"] for item in response.get("requirementStatuses", [])
            },
        )
