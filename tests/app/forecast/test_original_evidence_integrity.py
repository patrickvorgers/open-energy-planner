"""Protect historical Forecast Quality scoring when immutable block values are damaged."""

import asyncio
from contextlib import closing

import pytest
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select

from open_energy_planner.app import create_app
from open_energy_planner.storage.adapters.documents import SqlDocuments
from open_energy_planner.storage.adapters.forecast_ownership import block_ownership
from open_energy_planner.storage.adapters.lifecycle.schema import DOCUMENTS
from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository
from tests.app.forecast.support.solar_feedback import seed
from tests.database.support.forecast_blocks import change_stored_value

PLAN_ID = "forecast-block-evidence"
FORECAST_NAME = "forecast-" + "a" * 64 + ".json"


def archive_block_forecast(path):
    """Reuse the synthetic measured day, with a content-addressed forecast for the new plan."""
    seed(path)
    with closing(SqlPlanRepository(path)) as repository:
        solar = SqlDocuments(repository.engine, "solar")
        plan = repository.get_plan("synthetic-feedback-plan")
        original = solar.read("forecast-synthetic-solar-original.json")
        version = "a" * 64
        solar.write(FORECAST_NAME, {"forecast": {**original["forecast"], "version": version}})
        plan["input_snapshot"]["solar_evidence"][0]["forecast_version"] = version
        plan["plan_id"] = PLAN_ID
        repository.state["plan"] = plan
        repository.save()

        ownership = block_ownership().subquery()
        with repository.engine.connect() as connection:
            return connection.scalar(
                select(ownership.c.block_id)
                .join(DOCUMENTS, DOCUMENTS.c.id == ownership.c.document_id)
                .where(
                    DOCUMENTS.c.namespace == "solar",
                    DOCUMENTS.c.name == FORECAST_NAME,
                )
                .order_by(ownership.c.block_id)
                .limit(1)
            )


def test_retained_forecast_quality_does_not_score_changed_block_evidence(tmp_path):
    """An authenticated plan view reports unavailable evidence instead of scoring modified PV values."""
    block_id = archive_block_forecast(tmp_path)
    assert block_id is not None

    async def scenario():
        """Compare a healthy retained score with the same plan after its stored values change."""
        token = "forecast-block-evidence-token"
        headers = {"Authorization": "Bearer " + token}
        url = "/v1/forecast-quality/" + PLAN_ID
        async with TestClient(
            TestServer(create_app(tmp_path, token, source="home_assistant"))
        ) as client:
            response = await client.get(url, headers=headers)
            assert response.status == 200
            healthy = await response.json()
            assert healthy["series"][0]["metrics"]["mae_kwh"] == pytest.approx(0.07)

            with (
                closing(SqlPlanRepository(tmp_path)) as repository,
                repository.engine.begin() as connection,
            ):
                change_stored_value(connection, block_id, "ac_kwh")

            response = await client.get(url, headers=headers)
            assert response.status == 200
            result = await response.json()
            assert result["series"] == []
            assert "Original solar forecast evidence unavailable" in result["issues"]

    asyncio.run(scenario())
