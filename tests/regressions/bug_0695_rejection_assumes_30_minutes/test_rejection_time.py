"""Rejection never invents a time limit, and never loops between two tasks."""
from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

_TITLES = {"<page-a>": "Clean out the garage", "<page-b>": "Reply to the school email"}


def _page(page_id: str) -> dict[str, Any]:
    return {
        "id": page_id,
        "properties": {
            "Title": {"title": [{"plain_text": _TITLES[page_id]}]},
            "Time Estimate (min)": {"number": 90},
        },
    }


async def _reject(state: dict[str, Any], alternative: str | None) -> tuple[dict[str, Any], str]:
    from app.graph.nodes.rejection import rejection_node

    model = AsyncMock()
    model.ainvoke = AsyncMock(
        return_value=MagicMock(
            content=json.dumps(
                {
                    "alternative_task_id": alternative,
                    "user_message": "How about {task}?" if alternative else "No problem.",
                }
            )
        )
    )
    with (
        patch("app.models.llm", return_value=model),
        patch(
            "app.tools.notion.query_pending",
            AsyncMock(return_value={"results": [_page(p) for p in _TITLES]}),
        ),
        patch("app.tools.notion.get_page", AsyncMock(side_effect=lambda page_id: _page(page_id))),
        patch("app.tools.notion.update_property", AsyncMock()),
    ):
        result = await rejection_node({"peer": "<test-time>", "incoming": "nah", **state})
    return result, str(model.ainvoke.await_args.args[0][0].content)


def _active() -> dict[str, Any]:
    return {"page_id": "<page-b>", "title": _TITLES["<page-b>"], "rejection_count": 0}


@pytest.mark.asyncio
async def test_unknown_time_is_not_stated() -> None:
    _result, prompt = await _reject({"active_task": _active()}, "<page-a>")

    assert "AVAILABLE TIME: not stated" in prompt
    assert "MOOD: not stated" in prompt


@pytest.mark.asyncio
async def test_known_time_is_passed_on() -> None:
    _result, prompt = await _reject(
        {"active_task": _active(), "available_minutes": 20, "mood": "tired"}, "<page-a>"
    )

    assert "AVAILABLE TIME: 20 minutes" in prompt
    assert "MOOD: tired" in prompt


@pytest.mark.asyncio
async def test_two_tasks_are_not_offered_in_a_loop() -> None:
    first, _ = await _reject({"active_task": _active()}, "<page-a>")
    # The model tries to offer the first task again; it is no longer a candidate.
    second, prompt = await _reject({"recent_tasks": first["recent_tasks"]}, "<page-b>")

    remaining = prompt.split("REMAINING TASKS:")[1].split("AVAILABLE TIME:")[0]
    assert "<page-b>" not in remaining
    assert second["pending_outbound"][0]["notion_page_id"] is None
    assert {e["event"] for e in second["recent_tasks"]} == {"rejected"}

    from app.graph.nodes.rejection import _consecutive_rejection_count

    assert _consecutive_rejection_count(second["recent_tasks"], now=datetime.now(UTC)) == 2


@pytest.mark.asyncio
async def test_unlisted_id_without_a_token_is_dropped() -> None:
    state = {"active_task": _active()}
    from app.graph.nodes import rejection

    with patch.object(
        rejection, "_parse_rejection_response", return_value=("Want a break?", "<page-invented>")
    ):
        result, _ = await _reject(state, None)

    assert result["pending_outbound"][0]["notion_page_id"] is None
