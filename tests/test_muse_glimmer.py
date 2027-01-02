"""Tests for the local Muse-Glimmer option."""

import json
import sys

import anthropic
import pytest

import agent_tooling.agents.base as base_module
from agent_tooling.agents.base import BaseAgent
from agent_tooling.agents.muse import (
    DEFAULT_BASE_URL,
    MUSE_GLIMMER_MODEL,
    MuseGlimmerClient,
)
from agent_tooling.agents.ollama import OllamaAgent
from agent_tooling.tools.decorator import tool


@tool(name="fixture_lookup", description="Look up a fixture value.", auto_register=False)
def fixture_lookup(key: str) -> str:
    """Look up a fixture value.

    Args:
        key: Fixture key.
    """
    return {"answer": "fixture-42"}.get(key, "missing")


class FakeResponse:
    def __init__(self, status_code=200, payload=None, text=None):
        self.status_code = status_code
        self._payload = payload
        self.text = text if text is not None else json.dumps(payload or {})
        self.reason_phrase = "OK" if status_code < 400 else "Bad Request"

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


def _completion(content=None, reasoning=None, finish_reason="stop", tool_calls=None):
    message = {"role": "assistant", "content": content}
    if reasoning is not None:
        message["reasoning_content"] = reasoning
    if tool_calls is not None:
        message["tool_calls"] = tool_calls
    return {"choices": [{"message": message, "finish_reason": finish_reason}]}


def _install_fake_post(monkeypatch, responses):
    calls = []

    def fake_post(url, json=None, timeout=None):
        calls.append({"url": url, "json": json, "timeout": timeout})
        return responses.pop(0)

    monkeypatch.setattr("agent_tooling.agents.muse.httpx.post", fake_post)
    return calls


class TestMuseGlimmerPreset:
    def test_default_endpoint_and_request(self, monkeypatch):
        monkeypatch.delenv("MUSE_GLIMMER_BASE_URL", raising=False)
        calls = _install_fake_post(
            monkeypatch,
            [FakeResponse(payload=_completion("42", reasoning="13 + 29 = 42"))],
        )

        agent = BaseAgent(model="openai/muse-glimmer", tools=[], verbose=False)
        assert agent.provider == "openai"
        assert agent.model_name == MUSE_GLIMMER_MODEL
        assert isinstance(agent._client, MuseGlimmerClient)
        assert agent._client._base_url == DEFAULT_BASE_URL

        result = agent.chat("What is 13+29?")
        assert result == "42"
        assert "13 + 29 = 42" not in result

        assert len(calls) == 1
        call = calls[0]
        assert call["url"] == "http://127.0.0.1:8020/v1/chat/completions"
        assert call["timeout"] == 600.0
        payload = call["json"]
        assert payload["model"] == "muse-glimmer"
        assert payload["max_tokens"] == 4096
        assert payload["reasoning_effort"] == "low"
        assert "temperature" not in payload
        assert "top_p" not in payload
        assert "top_k" not in payload
        assert "tools" not in payload
        assert payload["messages"][0]["role"] == "system"
        assert payload["messages"][1] == {"role": "user", "content": "What is 13+29?"}

    def test_works_even_when_openhands_sdk_is_installed(self, monkeypatch):
        _install_fake_post(monkeypatch, [FakeResponse(payload=_completion("42"))])
        monkeypatch.setattr(base_module, "HAS_OPENHANDS_SDK", True)

        agent = BaseAgent(model="openai/muse-glimmer", tools=[], verbose=False)
        assert isinstance(agent._client, MuseGlimmerClient)
        assert agent.chat("What is 13+29?") == "42"

    def test_base_url_env_and_constructor_override(self, monkeypatch):
        monkeypatch.setenv("MUSE_GLIMMER_BASE_URL", "http://127.0.0.1:9999/v1/")
        agent = BaseAgent(model="openai/muse-glimmer", tools=[], verbose=False)
        assert agent._client._base_url == "http://127.0.0.1:9999/v1"

        custom = BaseAgent(
            model="openai/muse-glimmer",
            base_url="http://127.0.0.1:7777/v1/",
            tools=[],
            verbose=False,
        )
        assert custom._client._base_url == "http://127.0.0.1:7777/v1"

    def test_tool_round_trip(self, monkeypatch):
        calls = _install_fake_post(
            monkeypatch,
            [
                FakeResponse(
                    payload=_completion(
                        content=None,
                        reasoning="use the fixture tool",
                        finish_reason="tool_calls",
                        tool_calls=[
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {
                                    "name": "fixture_lookup",
                                    "arguments": json.dumps({"key": "answer"}),
                                },
                            }
                        ],
                    )
                ),
                FakeResponse(payload=_completion("The fixture value is fixture-42.")),
            ],
        )

        agent = BaseAgent(
            model="openai/muse-glimmer",
            tools=[fixture_lookup],
            verbose=False,
        )
        result = agent.chat("Use the fixture tool for key answer")
        assert "fixture-42" in result

        assert len(calls) == 2
        first = calls[0]["json"]
        assert first["tools"] == [
            {
                "type": "function",
                "function": {
                    "name": "fixture_lookup",
                    "description": "Look up a fixture value.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "key": {
                                "type": "string",
                                "description": "Fixture key.",
                            }
                        },
                        "required": ["key"],
                    },
                },
            }
        ]
        second_messages = calls[1]["json"]["messages"]
        assert second_messages[-2]["role"] == "assistant"
        assert second_messages[-2]["tool_calls"][0]["id"] == "call_1"
        assert second_messages[-1] == {
            "role": "tool",
            "tool_call_id": "call_1",
            "content": "fixture-42",
        }

    def test_too_small_max_tokens_returns_clear_error(self, monkeypatch):
        _install_fake_post(
            monkeypatch,
            [
                FakeResponse(
                    payload=_completion(
                        content=None,
                        reasoning="thinking used the whole budget",
                        finish_reason="length",
                    )
                )
            ],
        )
        agent = BaseAgent(
            model="openai/muse-glimmer",
            tools=[],
            verbose=False,
            max_tokens=64,
        )
        result = agent.chat("What is 13+29?")
        assert result.startswith("Error: LLM error (openai/muse-glimmer):")
        assert "max_tokens" in result
        assert "4096" in result
        assert "finish_reason=length" in result

    def test_empty_answer_is_not_silent(self, monkeypatch):
        _install_fake_post(monkeypatch, [FakeResponse(payload=_completion(content=None))])
        agent = BaseAgent(model="openai/muse-glimmer", tools=[], verbose=False)
        result = agent.chat("What is 13+29?")
        assert result.startswith("Error: LLM error (openai/muse-glimmer):")
        assert "empty final answer" in result

    def test_http_error_includes_server_detail(self, monkeypatch):
        _install_fake_post(
            monkeypatch,
            [
                FakeResponse(
                    status_code=400,
                    payload={
                        "error": {
                            "message": "This model's maximum context length is 32768 tokens",
                            "code": "context_length_exceeded",
                        }
                    },
                )
            ],
        )
        agent = BaseAgent(model="openai/muse-glimmer", tools=[], verbose=False)
        result = agent.chat("too long")
        assert result.startswith("Error: LLM error (openai/muse-glimmer):")
        assert "HTTP 400" in result
        assert "context_length_exceeded" in result

    def test_muse_glimmer_is_not_an_ollama_model(self):
        with pytest.raises(ValueError, match="not an Ollama model"):
            BaseAgent(model="muse-glimmer", tools=[], verbose=False)
        with pytest.raises(ValueError, match="not an Ollama model"):
            OllamaAgent(model="muse-glimmer", tools=[], verbose=False)


class TestExistingProvidersUnchanged:
    def test_ollama_still_uses_anthropic_fallback(self, monkeypatch):
        monkeypatch.setattr(base_module, "HAS_OPENHANDS_SDK", False)
        agent = BaseAgent(model="ollama/qwen3-coder", tools=[], verbose=False)
        assert isinstance(agent._client, anthropic.Anthropic)
        assert agent.provider == "ollama"

    def test_anthropic_still_uses_anthropic_sdk(self, monkeypatch):
        monkeypatch.setattr(base_module, "HAS_OPENHANDS_SDK", False)
        agent = BaseAgent(
            model="anthropic/claude-sonnet-4-20250514",
            tools=[],
            verbose=False,
        )
        assert isinstance(agent._client, anthropic.Anthropic)

    def test_openai_api_still_requires_openhands_sdk(self, monkeypatch):
        monkeypatch.setattr(base_module, "HAS_OPENHANDS_SDK", False)
        with pytest.raises(ValueError, match="requires OpenHands SDK"):
            BaseAgent(model="openai/gpt-4o", tools=[], verbose=False)


def test_cli_providers_lists_muse_glimmer(monkeypatch, capsys):
    from agent_tooling import cli

    monkeypatch.setattr(sys, "argv", ["agent-tooling", "--providers"])
    cli.main()
    out = capsys.readouterr().out
    assert "openai/muse-glimmer" in out
    assert "MUSE_GLIMMER_BASE_URL" in out
    muse_line = next(line for line in out.splitlines() if "openai/muse-glimmer" in line)
    assert "ollama" not in muse_line.lower()
