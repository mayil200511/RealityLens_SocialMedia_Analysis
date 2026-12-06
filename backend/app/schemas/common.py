"""Common success and error response schemas."""

from enum import StrEnum
from typing import Any, Generic, TypeVar

from pydantic import BaseModel, ConfigDict, model_validator

T = TypeVar("T")


class ApiResponse(BaseModel, Generic[T]):
    """Standard successful API response wrapper."""

    data: T


class ErrorDetail(BaseModel):
    code: str
    message: str
    details: list[dict[str, Any]] | None = None


class ErrorResponse(BaseModel):
    error: ErrorDetail


class HealthData(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: str


class MetricAvailability(StrEnum):
    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"


class MetricValue(BaseModel):
    """Represent missing metrics explicitly instead of encoding them as zero."""

    value: float | None
    availability: MetricAvailability
    reason: str | None = None

    @model_validator(mode="after")
    def validate_availability(self) -> "MetricValue":
        if self.availability == MetricAvailability.UNAVAILABLE and self.value is not None:
            raise ValueError("An unavailable metric must have a null value.")
        if self.availability == MetricAvailability.AVAILABLE and self.value is None:
            raise ValueError("An available metric must include a value.")
        return self

