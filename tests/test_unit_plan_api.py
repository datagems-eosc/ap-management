import json
from pathlib import Path

from fastapi.testclient import TestClient
from moma_management.domain.analytical_pattern import AnalyticalPattern

from ap_management.di import get_authentication_service, get_planner
from ap_management.main import app
from ap_management.services.planner import PlanResult, VerbosePlan

AP = AnalyticalPattern.model_validate(json.loads(
    (Path(__file__).parent.parent / "assets" / "01_ap_nl_to_sql.json").read_text()))


class _StubPlanner:
    async def plan(self, task, dataset_ids=None, *, allow_magic_operator=False, allow_web_search=False,
                   allow_model_knowledge=False):
        return PlanResult(
            ap=AP,
            state={"op": {"inputs": {"nl": task}}},
            verbose_plan=VerbosePlan(reasoning="because", steps=[]),
        )


def _post(body: dict) -> dict:
    app.dependency_overrides = {
        get_planner: _StubPlanner,
        get_authentication_service: lambda: None,
    }
    try:
        response = TestClient(app).post("/api/v1/aps/plan", json=body)
    finally:
        app.dependency_overrides = {}
    assert response.status_code == 200, response.text
    return response.json()


def test_plan_is_only_ap_and_state_by_default():
    """The DMM's contract is {ap, state}; nothing else unless asked for."""
    assert set(_post({"task": "list users"})) == {"ap", "state"}


def test_verbose_adds_verbose_plan():
    body = _post({"task": "list users", "verbose": True})

    assert set(body) == {"ap", "state", "verbose_plan"}
    assert body["verbose_plan"]["reasoning"] == "because"
