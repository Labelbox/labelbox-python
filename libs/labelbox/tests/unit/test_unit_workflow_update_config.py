from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest

from labelbox.schema.workflow.workflow import ProjectWorkflow


@pytest.fixture
def workflow(monkeypatch):
    monkeypatch.setattr(
        ProjectWorkflow, "check_validity", lambda self: {"errors": []}
    )
    client = MagicMock()
    client.execute.return_value = {"updateProjectWorkflow": None}
    now = datetime(2026, 12, 1, tzinfo=timezone.utc)
    return ProjectWorkflow(
        client=client,
        project_id="project_1",
        config={"nodes": [], "edges": []},
        created_at=now,
        updated_at=now,
    )


def sent_routes(workflow):
    _, params = workflow.client.execute.call_args[0]
    return params["input"]["routeDataRows"]


def test_update_config_sends_routes_for_removed_steps(workflow):
    workflow.update_config(
        reposition=False,
        route_data_rows={"removed_review": "rework", "removed_step": None},
    )

    assert sent_routes(workflow) == [
        {"closedQueueId": "removed_review", "redirectToQueueId": "rework"},
        {"closedQueueId": "removed_step", "redirectToQueueId": None},
    ]


def test_update_config_sends_no_routes_by_default(workflow):
    workflow.update_config(reposition=False)

    assert sent_routes(workflow) == []
