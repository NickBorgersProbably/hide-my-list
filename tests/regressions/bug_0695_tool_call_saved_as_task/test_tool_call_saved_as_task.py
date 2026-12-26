"""An answer without a known action is retried once, never saved as a normal task."""
from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

_TOOL_CALL = 'Let me check first. {"tool": "search_tasks", "arguments": {"query": "sink"}}'
_SAVE = json.dumps(
    {"action": "save", "title": "Call the plumber", "confirmation_message": "Got it — {task}."}
)


async def _run(answers: list[Any]) -> tuple[dict[str, Any], AsyncMock, AsyncMock, AsyncMock]:
    from app.graph.nodes.intake import intake_node

    model = AsyncMock()
    model.ainvoke = AsyncMock(
        side_effect=[a if isinstance(a, Exception) else MagicMock(content=a) for a in answers]
    )
    create = AsyncMock(return_value={"id": "<page-new>", "properties": {}})
    alert = AsyncMock()
    with (
        patch("app.models.llm", return_value=model),
        patch("app.tools.notion.create_task", create),
        patch("app.tools.notion.query_all", AsyncMock(return_value={"results": []})),
        patch("app.tools.ops_alerts.enqueue", alert),
    ):
        result = await intake_node(
            {"peer": "<test-tool-call>", "incoming": "need the plumber for the sink", "messages": []}
        )
    return result, model.ainvoke, create, alert


@pytest.mark.asyncio
async def test_retry_recovers_the_real_task() -> None:
    _result, ainvoke, create, alert = await _run([_TOOL_CALL, _SAVE])

    assert ainvoke.await_count == 2
    assert create.await_args.kwargs["title"] == "Call the plumber"
    alert.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("second", [_TOOL_CALL, TimeoutError()])
async def test_failed_retry_captures_honestly(second: Any) -> None:
    result, ainvoke, create, alert = await _run([_TOOL_CALL, second])

    assert ainvoke.await_count == 2
    assert create.await_args.kwargs["title"] == "need the plumber for the sink"
    alert.assert_awaited_once()
    assert "couldn't quite pin down" in result["pending_outbound"][0]["body"]


def test_only_known_actions_parse() -> None:
    from app.graph.nodes.intake import _parse_intake_response

    assert _parse_intake_response(_TOOL_CALL) is None
    assert _parse_intake_response('{"action": ["save"]}') is None
    assert _parse_intake_response(_SAVE) is not None
