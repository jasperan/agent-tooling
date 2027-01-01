"""OpenAI-compatible client for a local Muse-Glimmer server.

Muse-Glimmer is served behind an OpenAI-compatible API (ExLlamaV3 through
TabbyAPI). This client exposes the small Anthropic-style ``messages.create``
surface that ``BaseAgent.chat`` consumes, so the agent loop can use it without
changing the Ollama or Anthropic paths.
"""

import json
import os
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

import httpx

MUSE_GLIMMER_MODEL = "muse-glimmer"
DEFAULT_BASE_URL = "http://127.0.0.1:8020/v1"
BASE_URL_ENV = "MUSE_GLIMMER_BASE_URL"
DEFAULT_MAX_TOKENS = 4096
DEFAULT_TIMEOUT = 600.0
DEFAULT_REASONING_EFFORT = "low"


class MuseGlimmerError(RuntimeError):
    """Raised when the local Muse-Glimmer server cannot produce an answer."""


@dataclass
class _TextBlock:
    type: str
    text: str


@dataclass
class _ToolUseBlock:
    type: str
    id: str
    name: str
    input: Dict[str, Any]


@dataclass
class _Response:
    content: List[Any]
    stop_reason: Optional[str] = None


class _Messages:
    def __init__(self, client: "MuseGlimmerClient"):
        self._client = client

    def create(
        self,
        *,
        model: str,
        max_tokens: int,
        system: Optional[str] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        messages: Optional[List[Dict[str, Any]]] = None,
    ) -> _Response:
        return self._client._create(
            model=model,
            max_tokens=max_tokens,
            system=system,
            tools=tools,
            messages=messages,
        )


class MuseGlimmerClient:
    """Client for Muse-Glimmer's OpenAI-compatible chat completions endpoint."""

    def __init__(
        self,
        base_url: Optional[str] = None,
        timeout: float = DEFAULT_TIMEOUT,
        reasoning_effort: str = DEFAULT_REASONING_EFFORT,
    ):
        self._base_url = (base_url or os.environ.get(BASE_URL_ENV) or DEFAULT_BASE_URL).rstrip("/")
        self.base_url = self._base_url
        self.timeout = timeout
        self.reasoning_effort = reasoning_effort
        self.messages = _Messages(self)

    def _create(
        self,
        *,
        model: str,
        max_tokens: int,
        system: Optional[str] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        messages: Optional[List[Dict[str, Any]]] = None,
    ) -> _Response:
        payload: Dict[str, Any] = {
            "model": model or MUSE_GLIMMER_MODEL,
            "messages": _to_openai_messages(system, messages),
            "max_tokens": max_tokens,
            "reasoning_effort": self.reasoning_effort,
        }
        openai_tools = _to_openai_tools(tools)
        if openai_tools:
            payload["tools"] = openai_tools

        url = f"{self._base_url}/chat/completions"
        try:
            response = httpx.post(url, json=payload, timeout=self.timeout)
        except httpx.TimeoutException as e:
            raise MuseGlimmerError(
                f"Muse-Glimmer timed out after {self.timeout:g}s at {url}"
            ) from e
        except httpx.HTTPError as e:
            raise MuseGlimmerError(f"Could not reach Muse-Glimmer at {url}: {e}") from e

        if response.status_code >= 400:
            raise MuseGlimmerError(
                f"Muse-Glimmer returned HTTP {response.status_code}: {_error_detail(response)}"
            )

        try:
            data = response.json()
        except ValueError as e:
            raise MuseGlimmerError(
                f"Muse-Glimmer returned a non-JSON response (HTTP {response.status_code})"
            ) from e

        choices = data.get("choices") or []
        if not choices:
            raise MuseGlimmerError("Muse-Glimmer returned no choices")

        choice = choices[0]
        message = choice.get("message") or {}
        finish_reason = choice.get("finish_reason")
        content = _content_text(message.get("content"))
        tool_calls = message.get("tool_calls") or []

        blocks: List[Any] = []
        if content.strip():
            blocks.append(_TextBlock(type="text", text=content))
        for index, call in enumerate(tool_calls):
            if not isinstance(call, dict):
                continue
            function = call.get("function") or {}
            name = function.get("name") or ""
            blocks.append(
                _ToolUseBlock(
                    type="tool_use",
                    id=call.get("id") or f"call_{index}",
                    name=name,
                    input=_parse_tool_input(function.get("arguments"), name),
                )
            )

        if not blocks:
            if finish_reason == "length":
                raise MuseGlimmerError(
                    "Muse-Glimmer returned no final answer because thinking used all "
                    f"max_tokens (finish_reason=length, max_tokens={max_tokens}). "
                    "Increase max_tokens to at least 4096, or lower reasoning_effort."
                )
            raise MuseGlimmerError(
                f"Muse-Glimmer returned an empty final answer (finish_reason={finish_reason!r})"
            )

        return _Response(content=blocks, stop_reason=finish_reason)


def _to_openai_messages(
    system: Optional[str], messages: Optional[List[Dict[str, Any]]]
) -> List[Dict[str, Any]]:
    converted: List[Dict[str, Any]] = []
    if system:
        converted.append({"role": "system", "content": system})

    for message in messages or []:
        role = message.get("role", "user")
        content = message.get("content")

        if role == "assistant" and isinstance(content, list):
            text_parts: List[str] = []
            tool_calls: List[Dict[str, Any]] = []
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text":
                    text_parts.append(block.get("text", ""))
                elif block.get("type") == "tool_use":
                    tool_calls.append(
                        {
                            "id": block.get("id", ""),
                            "type": "function",
                            "function": {
                                "name": block.get("name", ""),
                                "arguments": json.dumps(block.get("input", {})),
                            },
                        }
                    )
            assistant_message: Dict[str, Any] = {
                "role": "assistant",
                "content": "".join(text_parts) or None,
            }
            if tool_calls:
                assistant_message["tool_calls"] = tool_calls
            converted.append(assistant_message)

        elif role == "user" and isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    converted.append(
                        {
                            "role": "tool",
                            "tool_call_id": block.get("tool_use_id", ""),
                            "content": _stringify(block.get("content", "")),
                        }
                    )
                elif isinstance(block, dict) and block.get("type") == "text":
                    converted.append({"role": "user", "content": block.get("text", "")})
                else:
                    converted.append({"role": "user", "content": _stringify(block)})

        else:
            converted.append(
                {
                    "role": role,
                    "content": _stringify(content) if content is not None else "",
                }
            )

    return converted


def _to_openai_tools(tools: Optional[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    converted: List[Dict[str, Any]] = []
    for tool in tools or []:
        if not isinstance(tool, dict) or not tool.get("name"):
            continue
        converted.append(
            {
                "type": "function",
                "function": {
                    "name": tool["name"],
                    "description": tool.get("description", ""),
                    "parameters": tool.get("input_schema", {"type": "object", "properties": {}}),
                },
            }
        )
    return converted


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text":
                parts.append(part.get("text", ""))
        return "".join(parts)
    return ""


def _parse_tool_input(raw: Any, name: str) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return {}
    if not isinstance(raw, str):
        raise MuseGlimmerError(f"Muse-Glimmer returned non-JSON arguments for tool '{name}'")
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as e:
        raise MuseGlimmerError(
            f"Muse-Glimmer returned invalid JSON arguments for tool '{name}': {e}"
        ) from e
    if not isinstance(parsed, dict):
        raise MuseGlimmerError(f"Muse-Glimmer returned non-object arguments for tool '{name}'")
    return parsed


def _stringify(value: Any) -> str:
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    return json.dumps(value, default=str)


def _error_detail(response: httpx.Response) -> str:
    try:
        data = response.json()
    except ValueError:
        return response.text.strip() or response.reason_phrase
    if isinstance(data, dict):
        error = data.get("error")
        if isinstance(error, dict):
            message = error.get("message")
            code = error.get("code") or error.get("type")
            if message:
                return f"{message} ({code})" if code else str(message)
        detail = data.get("detail")
        if detail:
            return str(detail)
    return response.text.strip() or response.reason_phrase
