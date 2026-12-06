"""Common schema shape tests."""

import pytest
from pydantic import ValidationError

from app.schemas.common import ApiResponse, HealthData, MetricAvailability, MetricValue


def test_success_response_uses_data_envelope() -> None:
    response = ApiResponse[HealthData](data=HealthData(status="ok"))
    assert response.model_dump() == {"data": {"status": "ok"}}


def test_health_schema_rejects_unexpected_fields() -> None:
    with pytest.raises(ValidationError):
        HealthData(status="ok", database="connected")


def test_unavailable_metric_cannot_be_encoded_as_zero() -> None:
    with pytest.raises(ValidationError):
        MetricValue(value=0, availability=MetricAvailability.UNAVAILABLE)


def test_available_zero_is_distinct_from_unavailable() -> None:
    metric = MetricValue(value=0, availability=MetricAvailability.AVAILABLE)
    assert metric.value == 0
