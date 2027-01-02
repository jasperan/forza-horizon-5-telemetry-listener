"""Tests for the optional LLM coaching module."""

import inspect
import sys

import pytest
from unittest.mock import patch, MagicMock, AsyncMock

import app
from src.api.routes import create_app
from src.coach.llm_coach import LLMCoach


SAMPLE_ALERTS = [
    {"rule": "tire_overheat", "message": "FL tire overheating (250F vs 180F avg)"},
    {"rule": "traction_loss", "message": "Rear traction loss detected"},
]

SAMPLE_LAP_STATS = {
    "lap_number": 3,
    "best_lap_time": 62.5,
    "last_lap_time": 64.1,
}


# ---------------------------------------------------------------------------
# Disabled by default
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_llm_coach_disabled_by_default():
    coach = LLMCoach()
    assert coach.enabled is False
    result = await coach.generate_tip(SAMPLE_ALERTS, SAMPLE_LAP_STATS)
    assert result is None


# ---------------------------------------------------------------------------
# Prompt formatting
# ---------------------------------------------------------------------------

def test_llm_coach_formats_prompt():
    coach = LLMCoach(enabled=True)
    prompt = coach._build_prompt(SAMPLE_ALERTS, SAMPLE_LAP_STATS)

    # Alert messages should appear in the prompt
    assert "FL tire overheating" in prompt
    assert "Rear traction loss detected" in prompt
    assert "tire_overheat" in prompt
    assert "traction_loss" in prompt

    # Lap stats should appear in the prompt
    assert "lap_number" in prompt
    assert "62.5" in prompt
    assert "64.1" in prompt


# ---------------------------------------------------------------------------
# Successful Ollama call
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@patch("src.coach.llm_coach.httpx")
async def test_llm_coach_calls_ollama(mock_httpx):
    mock_response = MagicMock()
    mock_response.json.return_value = {
        "response": "Ease off the throttle earlier in Turn 3 to save your front-left tire."
    }
    mock_response.raise_for_status = MagicMock()

    mock_client = AsyncMock()
    mock_client.post.return_value = mock_response
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_httpx.AsyncClient.return_value = mock_client

    coach = LLMCoach(enabled=True, model="qwen3.5:35b-a3b", ollama_url="http://localhost:11434")
    result = await coach.generate_tip(SAMPLE_ALERTS, SAMPLE_LAP_STATS)

    assert result is not None
    assert result["type"] == "llm_tip"
    assert "throttle" in result["message"]

    # Verify the post was called with the correct URL
    call_args = mock_client.post.call_args
    assert "/api/generate" in call_args[0][0]
    assert call_args[1]["json"]["model"] == "qwen3.5:35b-a3b"
    assert call_args[1]["json"]["stream"] is False


# ---------------------------------------------------------------------------
# Graceful degradation on failure
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@patch("src.coach.llm_coach.httpx")
async def test_llm_coach_handles_ollama_failure(mock_httpx):
    mock_client = AsyncMock()
    mock_client.post.side_effect = Exception("Connection refused")
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_httpx.AsyncClient.return_value = mock_client

    coach = LLMCoach(enabled=True)
    result = await coach.generate_tip(SAMPLE_ALERTS, SAMPLE_LAP_STATS)

    assert result is None


# ---------------------------------------------------------------------------
# Muse-Glimmer preset configuration
# ---------------------------------------------------------------------------

def test_ollama_default_unchanged():
    coach = LLMCoach(enabled=True)
    assert coach.provider == "ollama"
    assert coach.model == "qwen3.5:35b-a3b"
    assert coach.ollama_url == "http://localhost:11434"
    assert coach.timeout == 30.0


def test_muse_glimmer_preset_defaults():
    coach = LLMCoach(enabled=True, preset="muse-glimmer")
    assert coach.provider == "openai"
    assert coach.base_url == "http://127.0.0.1:8020/v1"
    assert coach.model == "muse-glimmer"
    assert coach.max_tokens == 4096
    assert coach.reasoning_effort == "low"
    assert coach.timeout == 600.0


def test_muse_glimmer_preset_url_override():
    coach = LLMCoach(
        enabled=True, preset="muse-glimmer", base_url="http://127.0.0.1:9000/v1/"
    )
    assert coach.base_url == "http://127.0.0.1:9000/v1"


def test_unknown_preset_is_rejected():
    with pytest.raises(ValueError):
        LLMCoach(enabled=True, preset="does-not-exist")


def test_base_url_requires_a_preset():
    with pytest.raises(ValueError):
        LLMCoach(enabled=True, base_url="http://127.0.0.1:8020/v1")


# ---------------------------------------------------------------------------
# Muse-Glimmer OpenAI-compatible route
# ---------------------------------------------------------------------------

def _openai_response(content, finish_reason="stop", reasoning="internal reasoning"):
    response = MagicMock()
    response.json.return_value = {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": content,
                    "reasoning_content": reasoning,
                },
                "finish_reason": finish_reason,
            }
        ]
    }
    response.raise_for_status = MagicMock()
    return response


def _mock_httpx(mock_httpx, responses):
    mock_client = AsyncMock()
    if len(responses) == 1:
        mock_client.post.return_value = responses[0]
    else:
        mock_client.post.side_effect = responses
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_httpx.AsyncClient.return_value = mock_client
    return mock_client


@pytest.mark.asyncio
@patch("src.coach.llm_coach.httpx")
async def test_muse_glimmer_posts_to_chat_completions(mock_httpx):
    mock_client = _mock_httpx(
        mock_httpx,
        [_openai_response("Brake earlier into Turn 3 to save the front-left tire.")],
    )

    coach = LLMCoach(enabled=True, preset="muse-glimmer")
    result = await coach.generate_tip(SAMPLE_ALERTS, SAMPLE_LAP_STATS)

    assert result == {
        "type": "llm_tip",
        "message": "Brake earlier into Turn 3 to save the front-left tire.",
    }
    call = mock_client.post.call_args
    assert call[0][0] == "http://127.0.0.1:8020/v1/chat/completions"
    payload = call[1]["json"]
    assert payload["model"] == "muse-glimmer"
    assert payload["stream"] is False
    assert payload["max_tokens"] == 4096
    assert payload["reasoning_effort"] == "low"
    assert payload["messages"][0]["role"] == "system"
    assert payload["messages"][1]["role"] == "user"
    assert "FL tire overheating" in payload["messages"][1]["content"]
    for sampling_key in ("temperature", "top_p", "top_k"):
        assert sampling_key not in payload
    assert call[1]["timeout"] == 600.0


@pytest.mark.asyncio
@patch("src.coach.llm_coach.httpx")
async def test_muse_glimmer_never_returns_reasoning_as_tip(mock_httpx):
    _mock_httpx(
        mock_httpx,
        [_openai_response("Ease the throttle out of Turn 2.", reasoning="secret chain")],
    )

    coach = LLMCoach(enabled=True, preset="muse-glimmer")
    result = await coach.generate_tip(SAMPLE_ALERTS, SAMPLE_LAP_STATS)

    assert result["message"] == "Ease the throttle out of Turn 2."
    assert "secret chain" not in result["message"]


@pytest.mark.asyncio
@patch("src.coach.llm_coach.httpx")
async def test_muse_glimmer_retries_when_thinking_exhausts_budget(mock_httpx):
    mock_client = _mock_httpx(
        mock_httpx,
        [
            _openai_response(None, finish_reason="length"),
            _openai_response("Short-shift into Turn 4.", finish_reason="stop"),
        ],
    )

    coach = LLMCoach(enabled=True, preset="muse-glimmer")
    result = await coach.generate_tip(SAMPLE_ALERTS, SAMPLE_LAP_STATS)

    assert result == {"type": "llm_tip", "message": "Short-shift into Turn 4."}
    assert mock_client.post.call_count == 2
    first_payload = mock_client.post.call_args_list[0][1]["json"]
    second_payload = mock_client.post.call_args_list[1][1]["json"]
    assert first_payload["max_tokens"] == 4096
    assert second_payload["max_tokens"] == 8192


@pytest.mark.asyncio
@patch("src.coach.llm_coach.httpx")
async def test_muse_glimmer_warns_instead_of_returning_empty_tip(mock_httpx, caplog):
    _mock_httpx(
        mock_httpx,
        [
            _openai_response(None, finish_reason="length"),
            _openai_response(None, finish_reason="length"),
        ],
    )

    coach = LLMCoach(enabled=True, preset="muse-glimmer")
    with caplog.at_level("WARNING"):
        result = await coach.generate_tip(SAMPLE_ALERTS, SAMPLE_LAP_STATS)

    assert result is None
    assert "no answer after retry" in caplog.text


@pytest.mark.asyncio
@patch("src.coach.llm_coach.httpx")
async def test_muse_glimmer_handles_request_failure(mock_httpx, caplog):
    mock_client = AsyncMock()
    mock_client.post.side_effect = Exception("Connection refused")
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_httpx.AsyncClient.return_value = mock_client

    coach = LLMCoach(enabled=True, preset="muse-glimmer")
    with caplog.at_level("WARNING"):
        result = await coach.generate_tip(SAMPLE_ALERTS, SAMPLE_LAP_STATS)

    assert result is None
    assert "request failed" in caplog.text


# ---------------------------------------------------------------------------
# CLI wiring
# ---------------------------------------------------------------------------

def test_cli_llm_preset_selects_muse_coach(monkeypatch):
    monkeypatch.setattr(
        sys,
        "argv",
        ["app.py", "--no-db", "--enable-llm", "--llm-preset", "muse-glimmer"],
    )
    monkeypatch.setattr(app, "create_pool", lambda **_: pytest.fail("--no-db must not touch Oracle"))
    built = {}

    def fake_create_app(*args, **kwargs):
        built.update(inspect.signature(create_app).bind_partial(*args, **kwargs).arguments)
        return object()

    monkeypatch.setattr(app, "create_app", fake_create_app)
    monkeypatch.setattr(app.uvicorn, "run", lambda *args, **kwargs: None)

    app.main()

    coach = built["hub"].llm_coach
    assert coach.enabled is True
    assert coach.provider == "openai"
    assert coach.base_url == "http://127.0.0.1:8020/v1"
    assert coach.model == "muse-glimmer"


def test_cli_llm_url_requires_preset(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["app.py", "--llm-url", "http://127.0.0.1:9000/v1"])
    with pytest.raises(SystemExit):
        app.parse_args()


def test_cli_enable_llm_alone_keeps_ollama(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["app.py", "--no-db", "--enable-llm"])
    monkeypatch.setattr(app, "create_pool", lambda **_: pytest.fail("--no-db must not touch Oracle"))
    built = {}

    def fake_create_app(*args, **kwargs):
        built.update(inspect.signature(create_app).bind_partial(*args, **kwargs).arguments)
        return object()

    monkeypatch.setattr(app, "create_app", fake_create_app)
    monkeypatch.setattr(app.uvicorn, "run", lambda *args, **kwargs: None)

    app.main()

    coach = built["hub"].llm_coach
    assert coach.provider == "ollama"
    assert coach.model == "qwen3.5:35b-a3b"
    assert coach.ollama_url == "http://localhost:11434"
