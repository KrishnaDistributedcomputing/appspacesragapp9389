"""Azure Model Context Protocol (MCP) server utilities for FinOps and cost management.

This module exposes a FastAPI router with endpoints that wrap the Azure Cost
Management APIs. The goal is to provide a lightweight MCP-compatible service
that can be called by tools to retrieve spending data, build FinOps reports and
surface actionable insights.

The router currently exposes two capabilities:

* ``/api/azure/cost/query`` — Runs an Azure Cost Management Usage query with
  optional grouping and granularity controls.
* ``/api/azure/cost/forecast`` — Retrieves the latest cost forecast for a
  subscription.

The endpoints expect service-principal credentials that have access to the
target subscription. These credentials are used to create an Azure Active
Directory ``ClientSecretCredential`` which authenticates requests against the
Cost Management service.
"""

from __future__ import annotations

from datetime import date
from typing import Dict, List, Literal, Optional

from azure.identity import ClientSecretCredential
from azure.mgmt.costmanagement import CostManagementClient
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, model_validator


router = APIRouter(prefix="/api/azure", tags=["azure-cost-management"])


class AzureCredentialInput(BaseModel):
    """Service-principal credentials required to authenticate with Azure."""

    tenant_id: str = Field(description="Azure Active Directory tenant ID")
    client_id: str = Field(description="Service principal application (client) ID")
    client_secret: str = Field(description="Service principal client secret")


class CostQueryRequest(AzureCredentialInput):
    """Payload for cost usage queries."""

    subscription_id: str = Field(description="Subscription to scope the query against")
    timeframe: Literal["BillingMonthToDate", "MonthToDate", "WeekToDate", "YearToDate", "Custom"] = Field(
        default="MonthToDate", description="Azure Cost Management timeframe preset"
    )
    granularity: Literal["Daily", "Monthly"] = Field(
        default="Daily", description="Level of granularity for cost aggregation"
    )
    metric: Literal["ActualCost", "AmortizedCost"] = Field(
        default="ActualCost", description="Cost metric to aggregate"
    )
    start_date: Optional[date] = Field(
        default=None,
        description="Custom timeframe start date; required when timeframe is 'Custom'",
    )
    end_date: Optional[date] = Field(
        default=None,
        description="Custom timeframe end date; required when timeframe is 'Custom'",
    )
    group_by: Optional[List[str]] = Field(
        default=None,
        description="List of Azure Cost Management dimensions to group results by",
    )

    @model_validator(mode="after")
    def validate_custom_dates(self) -> "CostQueryRequest":
        """Ensure that custom timeframes include both a start and end date."""

        if self.timeframe == "Custom":
            if not (self.start_date and self.end_date):
                msg = "start_date and end_date must be provided when timeframe is 'Custom'"
                raise ValueError(msg)
            if self.start_date > self.end_date:
                raise ValueError("start_date must be on or before end_date")
        return self


class CostForecastRequest(AzureCredentialInput):
    """Payload for retrieving forecast data."""

    subscription_id: str = Field(description="Subscription to scope the forecast against")
    timeframe: Literal["MonthToDate", "BillingMonthToDate", "Custom"] = Field(
        default="MonthToDate",
        description="Timeframe preset used by the forecast endpoint",
    )
    start_date: Optional[date] = Field(default=None, description="Custom forecast start date")
    end_date: Optional[date] = Field(default=None, description="Custom forecast end date")

    @model_validator(mode="after")
    def validate_custom_dates(self) -> "CostForecastRequest":
        if self.timeframe == "Custom":
            if not (self.start_date and self.end_date):
                msg = "start_date and end_date must be provided when timeframe is 'Custom'"
                raise ValueError(msg)
            if self.start_date > self.end_date:
                raise ValueError("start_date must be on or before end_date")
        return self


def _build_credential(payload: AzureCredentialInput) -> ClientSecretCredential:
    """Instantiate a ``ClientSecretCredential`` from the request payload."""

    try:
        credential = ClientSecretCredential(
            tenant_id=payload.tenant_id,
            client_id=payload.client_id,
            client_secret=payload.client_secret,
        )
        return credential
    except Exception as exc:  # pragma: no cover - azure library validation
        raise HTTPException(status_code=400, detail=f"Invalid Azure credentials: {exc}") from exc


def _create_cost_management_client(credential: ClientSecretCredential) -> CostManagementClient:
    """Create a ``CostManagementClient`` with reasonable error handling."""

    try:
        return CostManagementClient(credential=credential)
    except Exception as exc:  # pragma: no cover - azure library validation
        raise HTTPException(status_code=500, detail=f"Failed to initialize CostManagementClient: {exc}") from exc


def _subscription_scope(subscription_id: str) -> str:
    return f"/subscriptions/{subscription_id}"


@router.post("/cost/query")
def run_cost_query(payload: CostQueryRequest) -> Dict[str, object]:
    """Execute a cost usage query for a subscription."""

    credential = _build_credential(payload)
    client = _create_cost_management_client(credential)

    dataset: Dict[str, object] = {
        "granularity": payload.granularity,
        "aggregation": {
            "totalCost": {
                "name": payload.metric,
                "function": "Sum",
            }
        },
    }

    if payload.group_by:
        dataset["grouping"] = [
            {"type": "Dimension", "name": dimension} for dimension in payload.group_by
        ]

    query_definition: Dict[str, object] = {
        "type": "Usage",
        "timeframe": payload.timeframe,
        "dataset": dataset,
    }

    if payload.timeframe == "Custom":
        query_definition["timePeriod"] = {
            "from": payload.start_date.isoformat(),
            "to": payload.end_date.isoformat(),
        }

    try:
        result = client.query.usage(
            scope=_subscription_scope(payload.subscription_id),
            parameters=query_definition,
        )
        return result.as_dict()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Azure Cost Management query failed: {exc}") from exc


@router.post("/cost/forecast")
def get_cost_forecast(payload: CostForecastRequest) -> Dict[str, object]:
    """Fetch the latest cost forecast for a subscription."""

    credential = _build_credential(payload)
    client = _create_cost_management_client(credential)

    parameters: Dict[str, object] = {
        "type": "Usage",
        "timeframe": payload.timeframe,
    }

    if payload.timeframe == "Custom":
        parameters["timePeriod"] = {
            "from": payload.start_date.isoformat(),
            "to": payload.end_date.isoformat(),
        }

    try:
        forecast = client.forecast.list(
            scope=_subscription_scope(payload.subscription_id),
            parameters=parameters,
        )
        # ``forecast`` is an iterable of results; convert to list for JSON serialisation
        return {"value": [item.as_dict() for item in forecast]}
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Azure Cost Management forecast failed: {exc}") from exc
