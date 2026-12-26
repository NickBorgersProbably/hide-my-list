"""REJECT node: shame-safe rejection handling.

When the user rejects a suggested task, classifies the reason, updates
rejection count in Notion, and suggests an alternative.

Implements docs/ai-prompts/rejection.md behavior.
"""
from __future__ import annotations

import json
import re
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import structlog

from app.graph.context import (
    ledger_entry,
    record_task_event,
    record_turn_action,
    render_history,
    render_recent_tasks,
)
from app.graph.nodes._task_token import TASK_TOKEN, render_task_token
from app.graph.state import OutboundDraft, State

log = structlog.get_logger(__name__)

# The reply when nothing is on the hook: no active task and no fresh
# suggestion in the ledger. It names nothing, so it cannot name the wrong
# thing, and it leaves the next step with the user.
NOTHING_ACTIVE_BODY = (
    "No problem — nothing's on the hook right now. Want a suggestion when you're ready?"
)

# The reply when the model's message refers to an alternative the application
# cannot fill in (no listed alternative id, or no title for it).
NO_ALTERNATIVE_BODY = (
    "No problem — that helps me learn what works for you. "
    "Want me to find something different?"
)

def _has_fresh_suggestion(entries: Iterable[object] | None, *, now: datetime) -> bool:
    """Whether the recent-task ledger shows a titled suggestion from the last day.

    The checkpoint's `active_task` can be empty while the conversation still
    holds the suggestion the user is turning down (history and ledger carry
    it), and the rejection prompt reads that context. Only when both are
    empty is there nothing to reject. Same rule as `_declined_suggestion`.
    """
    return _declined_suggestion(entries, now=now) is not None


def _without_orphan_token(user_message: str) -> str:
    """Drop every sentence carrying a `{task}` token that no title can fill.

    Falls back to the no-alternative reply when nothing is left.
    """
    if TASK_TOKEN not in user_message:
        return user_message
    sentences = re.split(r"(?<=[.!?])\s+", user_message.strip())
    remainder = " ".join(s for s in sentences if TASK_TOKEN not in s).strip()
    return remainder or NO_ALTERNATIVE_BODY

_NOT_STATED = "not stated"


async def rejection_node(state: State) -> dict[str, Any]:
    """REJECT handler: classify rejection and suggest alternative."""
    peer = state.get("peer", "")
    incoming = state.get("incoming", "")

    if not state.get("active_task") and not _has_fresh_suggestion(
        state.get("recent_tasks"), now=datetime.now(UTC)
    ):
        # Nothing to turn down: no prompt, no Notion read or write, no ledger
        # event. Running the prompt here invites a `{task}` with no title.
        log.info("rejection_node.nothing_active")
        nothing: OutboundDraft = {
            "recipient": peer,
            "body": NOTHING_ACTIVE_BODY,
            "notion_page_id": None,
        }
        return {"pending_outbound": [nothing]}

    try:
        from langchain_core.messages import HumanMessage, SystemMessage

        from app.models import llm
        from app.prompts.loader import render_with_defaults
        from app.tools import notion
        active_task = state.get("active_task")
        # Unknown time or mood is shown as "not stated". A made-up 30 minutes
        # would rule out every longer task the user never excluded.
        available_minutes = state.get("available_minutes")
        time_context = f"{available_minutes} minutes" if available_minutes else _NOT_STATED
        mood = state.get("mood") or _NOT_STATED
        already_declined = _streak_page_ids(state.get("recent_tasks"), now=datetime.now(UTC))

        stored_title = (active_task.get("title") or "").strip() if active_task else ""
        rejected_page_id = active_task.get("page_id", "") if active_task else ""
        rejection_count_known: int | None = (
            int(active_task.get("rejection_count", 0) or 0) if active_task else None
        )
        if not rejected_page_id:
            # A "no" with nothing active declines the alternative offered last
            # turn: an offer is only `suggested` in the ledger, never active, so
            # without this the second and every later "no" in a run would leave
            # no `rejected` trace and the streak could never reach three.
            declined = _declined_suggestion(state.get("recent_tasks"), now=datetime.now(UTC))
            if declined is not None:
                rejected_page_id, stored_title = declined
        task_title = stored_title or "the suggested task"
        rejection_streak = (
            _consecutive_rejection_count(state.get("recent_tasks"), now=datetime.now(UTC))
            + 1
        )

        # Fetch remaining tasks for alternative suggestion
        tasks_raw = await notion.query_pending()
        tasks = tasks_raw.get("results", [])
        remaining = [
            {
                "id": t.get("id", ""),
                "title": _extract_title(t.get("properties", {})),
                "work_type": _extract_select(t.get("properties", {}), "Work Type"),
                "time_estimate": _extract_number(t.get("properties", {}), "Time Estimate (min)", 30),
            }
            for t in tasks
            if t.get("id", "") != rejected_page_id and t.get("id", "") not in already_declined
        ]

        # Load rejection prompt
        prompt_text = render_with_defaults(
            "rejection.md.j2",
            {
                "task_title": task_title,
                "rejection_reason": incoming,
                "remaining_tasks_json": json.dumps(remaining[:10], indent=2),
                "time_context": time_context,
                "mood": mood,
                "conversation_history": render_history(state.get("messages")),
                "recent_tasks": render_recent_tasks(
                    state.get("recent_tasks"), now=datetime.now(UTC)
                ),
                "rejection_streak": rejection_streak,
            },
            defaults={
                "task_title": "the suggested task",
                "rejection_reason": "",
                "remaining_tasks_json": "[]",
                "time_context": _NOT_STATED,
                "mood": _NOT_STATED,
                "conversation_history": "No prior context.",
                "recent_tasks": "None yet.",
                "rejection_streak": 1,
            },
        )

        model = llm("medium", caller="rejection")
        messages = [
            SystemMessage(content=prompt_text),
            HumanMessage(content=f"The user said: {incoming!r}"),
        ]

        response = await model.ainvoke(messages)
        response_text = str(response.content).strip()

        user_message, alternative_id = _parse_rejection_response(
            response_text, incoming, rejection_streak
        )
        alternative_title = _alternative_task_title(alternative_id, remaining)
        if alternative_title:
            user_message = render_task_token(user_message, title=alternative_title)
        elif TASK_TOKEN in user_message:
            # A token with no listed, titled alternative behind it would reach
            # the user verbatim, and the id names nothing the user was shown.
            log.info(
                "rejection_node.orphan_task_token",
                had_alternative_id=bool(alternative_id),
            )
            user_message = _without_orphan_token(user_message)
            alternative_id = None
        else:
            # An id that names no listed task is not an offer.
            alternative_id = None

        # Update rejection count in Notion
        turn_actions = list(state.get("turn_actions") or [])
        if rejected_page_id:
            try:
                if rejection_count_known is None:
                    # Declined from the ledger: read the stored count so the
                    # bump never overwrites a higher value.
                    page = await notion.get_page(page_id=rejected_page_id)
                    rejection_count_known = _extract_number(
                        page.get("properties", {}), "Rejection Count", 0
                    )
                await notion.update_property(
                    page_id=rejected_page_id,
                    prop_json={
                        "properties": {
                            "Rejection Count": {"number": rejection_count_known + 1}
                        }
                    },
                )
                turn_actions = record_turn_action(
                    turn_actions, action="notion.update_property", page_id=rejected_page_id
                )
            except Exception:
                log.exception("rejection_node.notion_update_failed", page_id=rejected_page_id)

        draft: OutboundDraft = {
            "recipient": peer,
            "body": user_message,
            "notion_page_id": alternative_id,
        }
        if alternative_title:
            draft["notion_page_title"] = alternative_title

        # The ledger remembers both halves of the exchange: the declined page as
        # `rejected`, then the offered alternative as `suggested`. Recorded in
        # that order at the same instant, so the alternative is the ledger's
        # newest entry and a bare "done" next turn anchors to it. Only a listed
        # alternative with a real title is recorded — an id the model invented
        # names nothing the user was shown.
        now = datetime.now(UTC)
        recent_tasks = list(state.get("recent_tasks") or [])
        if rejected_page_id:
            known = ledger_entry(recent_tasks, rejected_page_id)
            recent_tasks = record_task_event(
                recent_tasks,
                page_id=rejected_page_id,
                title=stored_title,
                kind=known["kind"] if known else "task",
                event="rejected",
                now=now,
            )
        if alternative_id and alternative_title and alternative_title.strip():
            recent_tasks = record_task_event(
                recent_tasks,
                page_id=alternative_id,
                title=alternative_title,
                kind="task",
                event="suggested",
                now=now,
            )
            turn_actions = record_turn_action(
                turn_actions, action="suggest", page_id=alternative_id
            )

        log.info(
            "rejection_node.alternative",
            alternative_id=alternative_id,
            alternative_recorded=bool(alternative_id and alternative_title),
        )
        return {
            "pending_outbound": [draft],
            "active_task": None,
            "conversation_state": "selection",
            "recent_tasks": recent_tasks,
            "turn_actions": turn_actions,
        }

    except Exception:
        log.exception("rejection_node.error", peer=peer)
        body = (
            "Nothing's wrong with you. Want to step away for a bit?"
            if _is_distress(incoming)
            else "No problem. I'm here whenever you're ready."
        )
        fallback: OutboundDraft = {
            "recipient": peer,
            "body": body,
            "notion_page_id": None,
        }
        return {"pending_outbound": [fallback]}


_REJECTION_STREAK_FRESHNESS = timedelta(hours=24)

_DISTRESS_PATTERN = re.compile(
    r"\b(useless|wrong with me|hate myself|i'?m? ?(a )?failure|can'?t do anything)\b",
    re.IGNORECASE,
)


_DECLINED_SUGGESTION_FRESHNESS = timedelta(hours=24)


def _declined_suggestion(
    recent_tasks: Iterable[object] | None,
    *,
    now: datetime,
) -> tuple[str, str] | None:
    """The newest titled `suggested` ledger entry from the last 24 h, as (page_id, title).

    With nothing active, a rejection declines the alternative offered last
    turn. An older suggestion belongs to a different sitting and is skipped.
    """
    for raw in recent_tasks or []:
        if not isinstance(raw, dict) or raw.get("event") != "suggested":
            continue
        page_id = raw.get("page_id")
        title = raw.get("title")
        if not isinstance(page_id, str) or not page_id:
            continue
        if not isinstance(title, str) or not title.strip():
            continue
        at = _parse_entry_at(raw.get("at"))
        if at is None or now - at > _DECLINED_SUGGESTION_FRESHNESS:
            return None
        return page_id, title.strip()
    return None


def _consecutive_rejection_count(
    recent_tasks: Iterable[object] | None,
    *,
    now: datetime | None = None,
) -> int:
    """Count consecutive `rejected` ledger events before this turn's rejection.

    State has no dedicated counter for "rejections in a row this session", so
    the escalation rule in docs/ai-prompts/rejection.md (Escalation After
    Multiple Rejections) derives it from the recent-task ledger: walk the
    ledger in its stored (newest-first) order, skip the pending `suggested`
    entry (the alternative offered last turn, not itself a rejection), and
    count `rejected` entries until a `completed`, `added`, `reminded`, or
    `nudged` event breaks the streak. A `rejected` entry older than
    `_REJECTION_STREAK_FRESHNESS` also breaks it: a "no" from days ago is a
    different sitting, not part of this run. The caller adds 1 for the
    rejection this turn is currently handling.
    """
    return len(_streak_entries(recent_tasks, now=now))


def _streak_page_ids(
    recent_tasks: Iterable[object] | None, *, now: datetime | None = None
) -> set[str]:
    """Pages declined in the current run of rejections.

    They are not offered again. The ledger keeps one event per page, so offering
    one again would also overwrite its `rejected` entry and hold the streak
    below the exit ramp.
    """
    ids = (entry.get("page_id") for entry in _streak_entries(recent_tasks, now=now))
    return {page_id for page_id in ids if isinstance(page_id, str) and page_id}


def _streak_entries(
    recent_tasks: Iterable[object] | None, *, now: datetime | None = None
) -> list[dict[str, Any]]:
    """The `rejected` ledger entries of the current run, newest first."""
    reference = now or datetime.now(UTC)
    entries: list[dict[str, Any]] = []
    for raw in recent_tasks or []:
        if not isinstance(raw, dict):
            continue
        event = raw.get("event")
        if event == "suggested":
            continue
        if event == "rejected":
            at = _parse_entry_at(raw.get("at"))
            if at is not None and reference - at > _REJECTION_STREAK_FRESHNESS:
                break
            entries.append(raw)
            continue
        break
    return entries


def _parse_entry_at(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _is_distress(text: str) -> bool:
    """True when the message contains self-blame or distress signals."""
    return bool(_DISTRESS_PATTERN.search(text))


def _parse_rejection_response(
    response_text: str,
    incoming: str = "",
    rejection_streak: int = 1,
) -> tuple[str, str | None]:
    """Parse LLM JSON response. Returns (user_message, alternative_task_id).

    Distress and streak >= 3 are hard exits that take priority over model
    output: distress is checked before JSON parsing so valid model JSON cannot
    bypass the shame-safe exit ramp.
    """
    if _is_distress(incoming):
        return "Nothing's wrong with you. Want to step away for a bit?", None
    if rejection_streak >= 3:
        return (
            "Sometimes the brain just isn't in task mode. "
            "That's not a failure — it's information. "
            "Want to describe how you're feeling, or would a break help? "
            "No pressure — I'll be here when you're ready."
        ), None
    json_match = re.search(r"\{.*\}", response_text, re.DOTALL)
    if json_match:
        try:
            loaded = json.loads(json_match.group())
            if not isinstance(loaded, dict):
                return response_text[:300], None
            data = cast(dict[str, Any], loaded)
            user_message = data.get("user_message", response_text[:300])
            alternative_id = data.get("alternative_task_id")
            user_message_str = user_message if isinstance(user_message, str) else response_text[:300]
            alternative_id_str = alternative_id if isinstance(alternative_id, str) else None
            # At streak >= 3 the spec requires no alternative task regardless of
            # what the model returned.
            if rejection_streak >= 3:
                alternative_id_str = None
            return user_message_str, alternative_id_str
        except json.JSONDecodeError:
            pass
    return response_text[:300] if response_text else "No problem. I'm here whenever you're ready.", None


def _alternative_task_title(
    alternative_id: str | None,
    remaining: list[dict[str, Any]],
) -> str | None:
    """Return the title the model selected as the alternative, if it exists."""
    if not alternative_id:
        return None

    title_by_id = {
        task.get("id"): task.get("title")
        for task in remaining
        if isinstance(task.get("id"), str) and isinstance(task.get("title"), str)
    }
    return title_by_id.get(alternative_id)


def _extract_title(props: dict[str, Any]) -> str:
    title_prop = props.get("Title", {})
    if not isinstance(title_prop, dict):
        return ""
    items = title_prop.get("title", [])
    if not isinstance(items, list):
        return ""
    parts: list[str] = []
    for item in items:
        if isinstance(item, dict):
            plain_text = item.get("plain_text", "")
            if isinstance(plain_text, str):
                parts.append(plain_text)
    return "".join(parts)


def _extract_select(props: dict[str, Any], key: str) -> str:
    prop = props.get(key, {})
    if not isinstance(prop, dict):
        return ""
    sel = prop.get("select") or {}
    if not isinstance(sel, dict):
        return ""
    name = sel.get("name", "")
    return name if isinstance(name, str) else ""


def _extract_number(props: dict[str, Any], key: str, default: int = 0) -> int:
    prop = props.get(key, {})
    if not isinstance(prop, dict):
        return default
    num = prop.get("number")
    return int(num) if num is not None else default
