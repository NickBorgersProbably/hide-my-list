"""Tests for app/models.py — LLM provider factory and LangSmith guard."""
from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

import pytest


def test_model_tiers_json_exists() -> None:
    """setup/model-tiers.json must exist and contain all required tiers."""
    tiers_path = Path(__file__).parent.parent.parent / "setup" / "model-tiers.json"
    assert tiers_path.is_file(), f"model-tiers.json not found at {tiers_path}"

    import json
    data = json.loads(tiers_path.read_text(encoding="utf-8"))

    required_tiers = {"expensive", "medium", "cheap", "reminder"}
    missing = required_tiers - set(data.keys())
    assert not missing, f"model-tiers.json missing tiers: {sorted(missing)}"


def test_all_tiers_have_known_model_id() -> None:
    """All model IDs in model-tiers.json must be a local alias or a known provider's.

    The allowlist mirrors app.models — the proxy is the
    source of truth for which aliases actually resolve; this check only catches
    typos at startup. Importing the constant keeps the two in lockstep.
    """
    import json

    from app.models import _LOCAL_MODELS, _VALID_MODEL_PREFIXES
    tiers_path = Path(__file__).parent.parent.parent / "setup" / "model-tiers.json"
    data = json.loads(tiers_path.read_text(encoding="utf-8"))

    for tier, model_id in data.items():
        if tier in {"expensive", "medium", "cheap", "reminder"}:
            assert model_id in _LOCAL_MODELS or model_id.startswith(_VALID_MODEL_PREFIXES), (
                f"Tier '{tier}' model '{model_id}' must be one of {sorted(_LOCAL_MODELS)} "
                f"or start with one of {_VALID_MODEL_PREFIXES}"
            )


def test_langsmith_guard_fires_when_tracing_without_export_flag() -> None:
    """LangSmith guard must refuse startup when LANGSMITH_TRACING=true without export flag."""
    # Reset the lru_cache so the guard runs fresh
    from app import models as models_module
    from app.models import _load_model_tiers  # noqa: F401
    models_module._load_model_tiers.cache_clear()

    with patch.dict(
        os.environ,
        {"LANGSMITH_TRACING": "true"},
        clear=False,
    ):
        # Ensure ALLOW_PRIVATE_TRACE_EXPORT is not set
        env = dict(os.environ)
        env.pop("ALLOW_PRIVATE_TRACE_EXPORT", None)

        with patch.dict(os.environ, env, clear=True):
            with pytest.raises(RuntimeError, match="ALLOW_PRIVATE_TRACE_EXPORT"):
                models_module._load_model_tiers.cache_clear()
                models_module._load_model_tiers()

    # Reset cache after test
    models_module._load_model_tiers.cache_clear()


def test_langsmith_guard_passes_when_export_explicitly_allowed() -> None:
    """LangSmith guard must pass when ALLOW_PRIVATE_TRACE_EXPORT=true."""
    from app import models as models_module
    models_module._load_model_tiers.cache_clear()

    with patch.dict(
        os.environ,
        {
            "LANGSMITH_TRACING": "true",
            "ALLOW_PRIVATE_TRACE_EXPORT": "true",
        },
        clear=False,
    ):
        # Should not raise
        result = models_module._load_model_tiers()
        assert "expensive" in result

    models_module._load_model_tiers.cache_clear()


def test_langsmith_guard_passes_when_tracing_disabled() -> None:
    """LangSmith guard must not fire when LANGSMITH_TRACING is not set."""
    from app import models as models_module
    models_module._load_model_tiers.cache_clear()

    env = dict(os.environ)
    env.pop("LANGSMITH_TRACING", None)
    env.pop("ALLOW_PRIVATE_TRACE_EXPORT", None)

    with patch.dict(os.environ, env, clear=True):
        result = models_module._load_model_tiers()
        assert "expensive" in result
        assert "reminder" in result

    models_module._load_model_tiers.cache_clear()


def test_valid_tier_returns_llm_instance() -> None:
    """llm(tier) must return a runnable wrapping ChatOpenAI for valid tiers.

    The returned object is a RunnableBinding (from with_config) that wraps a
    ChatOpenAI instance with the observability callback attached. We verify
    that the inner bound model is a ChatOpenAI.
    """
    from app import models as models_module
    models_module._load_model_tiers.cache_clear()

    env = dict(os.environ)
    env.pop("LANGSMITH_TRACING", None)
    env.setdefault("LLM_PROXY_API_KEY", "test-key-not-used")
    env.setdefault("LLM_PROXY_BASE_URL", "https://proxy.test/v1")

    with patch.dict(os.environ, env, clear=True):
        from langchain_core.runnables import RunnableBinding
        from langchain_openai import ChatOpenAI
        result = models_module.llm("medium")
        # with_config wraps the model in a RunnableBinding
        assert isinstance(result, RunnableBinding)
        assert isinstance(result.bound, ChatOpenAI)

    models_module._load_model_tiers.cache_clear()


def test_llm_constructs_chatopenai_with_expected_kwargs() -> None:
    """llm() must pass tier model id, temperature, max_tokens, base_url, and api_key to ChatOpenAI."""
    import json
    from pathlib import Path
    from unittest.mock import MagicMock, patch

    from app import models as models_module
    models_module._load_model_tiers.cache_clear()

    tiers_path = Path(__file__).parent.parent.parent / "setup" / "model-tiers.json"
    expected_model = json.loads(tiers_path.read_text(encoding="utf-8"))["medium"]

    fake_instance = MagicMock()
    fake_instance.with_config.return_value = fake_instance

    env = {k: v for k, v in os.environ.items() if k not in ("LANGSMITH_TRACING",)}
    env["LLM_PROXY_BASE_URL"] = "https://proxy.test/v1"
    env["LLM_PROXY_API_KEY"] = "test-key"

    with patch.dict(os.environ, env, clear=True):
        with patch("app.models.ChatOpenAI", return_value=fake_instance) as mock_cls:
            models_module.llm("medium", temperature=0.0, caller="test")
            call_kwargs = mock_cls.call_args.kwargs
            assert call_kwargs["model"] == expected_model
            assert call_kwargs["temperature"] == 0.0
            # medium is an uncapped tier: it must NOT carry an output-token cap.
            # A cap (formerly hardcoded 1024) truncates intake's think+JSON and
            # the truncated output silently falls back to a non-reminder task.
            assert "max_tokens" not in call_kwargs
            assert call_kwargs["base_url"] == "https://proxy.test/v1"
            assert call_kwargs["api_key"] == "test-key"
            # Both must be explicit. Falling back to the SDK defaults is how a
            # wedged model host turned into a 30-minute hang per call.
            assert call_kwargs["timeout"] == models_module._DEFAULT_REQUEST_TIMEOUT_SECONDS
            assert call_kwargs["max_retries"] == models_module._DEFAULT_MAX_RETRIES
            # Pinned literally: two retries absorb the proxy's paired instant
            # 500s after an idle gap (the first SDK retry lands on the same
            # condition ~0.5 s later); one would not.
            assert call_kwargs["max_retries"] == 2

    models_module._load_model_tiers.cache_clear()


def test_max_tokens_per_tier() -> None:
    """Tiers control model aliases and output caps; caller plus LLM_REASONING_CALLERS controls think.

    The output-token cap was a Claude-era default that truncated the local model's
    think+structured-JSON intake output. Non-cheap tiers (medium/expensive/reminder)
    send no cap so structured-JSON output is never truncated; cheap (intent classifier)
    only emits a label and keeps a small cap.
    """
    from unittest.mock import MagicMock, patch

    from app import models as models_module

    fake_instance = MagicMock()
    fake_instance.with_config.return_value = fake_instance

    env = {k: v for k, v in os.environ.items() if k not in ("LANGSMITH_TRACING",)}
    env["LLM_PROXY_BASE_URL"] = "https://proxy.test/v1"
    env["LLM_PROXY_API_KEY"] = "test-key"

    with patch.dict(os.environ, env, clear=True):
        for tier in ("medium", "expensive", "reminder"):
            models_module._load_model_tiers.cache_clear()
            with patch("app.models.ChatOpenAI", return_value=fake_instance) as mock_cls:
                models_module.llm(tier, caller="test")
                assert "max_tokens" not in mock_cls.call_args.kwargs, (
                    f"{tier} tier must not cap output tokens; "
                    f"got {mock_cls.call_args.kwargs.get('max_tokens')!r}"
                )

        models_module._load_model_tiers.cache_clear()
        with patch("app.models.ChatOpenAI", return_value=fake_instance) as mock_cls:
            models_module.llm("cheap", caller="test")
            assert mock_cls.call_args.kwargs.get("max_tokens") == 1024, (
                "cheap tier (label-only classifier) keeps a small output cap"
            )

    models_module._load_model_tiers.cache_clear()


def test_llm_raises_when_llm_proxy_base_url_missing() -> None:
    """llm() must raise RuntimeError when LLM_PROXY_BASE_URL is unset."""
    from app import models as models_module
    models_module._load_model_tiers.cache_clear()

    env = {
        k: v for k, v in os.environ.items()
        if k not in ("LANGSMITH_TRACING", "LLM_PROXY_BASE_URL")
    }
    env.pop("LLM_PROXY_BASE_URL", None)
    env["LLM_PROXY_API_KEY"] = "test-key"

    with patch.dict(os.environ, env, clear=True):
        with pytest.raises(RuntimeError, match="LLM_PROXY_BASE_URL"):
            models_module.llm("medium")

    models_module._load_model_tiers.cache_clear()


def test_llm_raises_when_llm_proxy_api_key_missing() -> None:
    """llm() must raise RuntimeError when LLM_PROXY_API_KEY is unset."""
    from app import models as models_module
    models_module._load_model_tiers.cache_clear()

    env = {
        k: v for k, v in os.environ.items()
        if k not in ("LANGSMITH_TRACING", "LLM_PROXY_API_KEY")
    }
    env.pop("LLM_PROXY_API_KEY", None)
    env["LLM_PROXY_BASE_URL"] = "https://proxy.test/v1"

    with patch.dict(os.environ, env, clear=True):
        with pytest.raises(RuntimeError, match="LLM_PROXY_API_KEY"):
            models_module.llm("medium")

    models_module._load_model_tiers.cache_clear()


def _llm_env() -> dict[str, str]:
    env = dict(os.environ)
    env.pop("LANGSMITH_TRACING", None)
    env.pop("LLM_REASONING_CALLERS", None)
    env.setdefault("LLM_PROXY_API_KEY", "test-key-not-used")
    env.setdefault("LLM_PROXY_BASE_URL", "https://proxy.test/v1")
    return env


def test_think_is_explicit_and_off_unless_the_caller_reasons_by_default() -> None:
    """Every call sends extra_body={'think': <bool>}; only the default reasoning
    callers (cannot_finish, need_help, interaction_review, selection, classify) get True when
    LLM_REASONING_CALLERS is unset.

    The proxy forwards `think` to Ollama. Reasoning turns spend thousands of
    tokens per call on a single-slot model host and run into the proxy's
    per-request timeout, so a call reasons only where the eval suite showed
    accuracy depends on it.
    """
    from app import models as models_module
    models_module._load_model_tiers.cache_clear()

    with patch.dict(os.environ, _llm_env(), clear=True):
        for tier in ("cheap", "medium", "expensive", "reminder"):
            for caller in ("intake", "chat", "rejection", None):
                bound = models_module.llm(tier, caller=caller).bound  # unwrap RunnableBinding
                assert getattr(bound, "extra_body", None) == {"think": False}, (
                    f"{tier}/{caller} must send think=false; "
                    f"got extra_body={getattr(bound, 'extra_body', None)!r}"
                )
        for caller in ("cannot_finish", "need_help", "interaction_review", "selection", "classify"):
            assert models_module.llm("medium", caller=caller).bound.extra_body == {"think": True}

    models_module._load_model_tiers.cache_clear()


def test_llm_reasoning_callers_env_replaces_the_default() -> None:
    """LLM_REASONING_CALLERS names exactly the callers that send think=true; empty = none."""
    from app import models as models_module
    models_module._load_model_tiers.cache_clear()

    env = _llm_env()
    env["LLM_REASONING_CALLERS"] = " intake , chat"
    with patch.dict(os.environ, env, clear=True):
        assert models_module.llm("medium", caller="intake").bound.extra_body == {"think": True}
        assert models_module.llm("medium", caller="chat").bound.extra_body == {"think": True}
        assert models_module.llm("medium", caller="need_help").bound.extra_body == {"think": False}

    env["LLM_REASONING_CALLERS"] = ""
    with patch.dict(os.environ, env, clear=True):
        for caller in ("interaction_review", "cannot_finish", "need_help", "intake"):
            assert models_module.llm("medium", caller=caller).bound.extra_body == {"think": False}

    models_module._load_model_tiers.cache_clear()


def test_invalid_tier_raises_value_error() -> None:
    """llm() with unknown tier must raise ValueError."""
    from app import models as models_module
    models_module._load_model_tiers.cache_clear()

    env = dict(os.environ)
    env.pop("LANGSMITH_TRACING", None)
    env.setdefault("LLM_PROXY_API_KEY", "test-key-not-used")
    env.setdefault("LLM_PROXY_BASE_URL", "https://proxy.test/v1")

    with patch.dict(os.environ, env, clear=True):
        with pytest.raises(ValueError, match="Unknown model tier"):
            models_module.llm("nonexistent_tier")  # type: ignore[arg-type]

    models_module._load_model_tiers.cache_clear()


def test_a_reasoning_call_on_the_capped_tier_gets_room_for_its_label() -> None:
    """The proxy counts reasoning against max_tokens, so the classifier's cap is raised."""
    from app import models as models_module
    models_module._load_model_tiers.cache_clear()

    with patch.dict(os.environ, _llm_env(), clear=True):
        assert models_module.llm("cheap", caller="classify").bound.max_tokens == 1024 + 3072
        assert models_module.llm("cheap", caller="reward_motif").bound.max_tokens == 1024
        assert models_module.llm("medium", caller="need_help").bound.max_tokens is None

    models_module._load_model_tiers.cache_clear()
