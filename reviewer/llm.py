"""The swappable LLM (5.1): one OpenAI-style chat client for Groq and Gemini, a dev cache and a call counter.

Both providers serve the OpenAI chat completions API with tools (docs checked 2026-12-22), so one code path
covers both. Only the base URL, the key and the model change. Written on httpx (already pinned), with no new
dependency (approved). Messages and tools use the OpenAI format, so 5.3 can pass MCP tool schemas (JSON
Schema) as they are.

Data (D18): only public or our own code is ever sent. Gemini's free tier lets Google use prompts and have
humans read them. Groq does not keep inference data by default.

Never logged or cached: the API key. The cache holds prompts and replies only.
"""

import asyncio
import hashlib
import json
import logging
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic
from typing import Any

import httpx
from pydantic import SecretStr

from reviewer.config import Settings

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Provider:
    name: str
    base_url: str
    default_model: str
    key_setting: str
    # Least time between two requests (5.6). Gemini's free tier allows 5 requests per minute; an agent loop sends
    # several in a row, and Gemini sends no rate-limit or Retry-After headers, so the client spaces them itself.
    min_interval_seconds: float = 0.0


PROVIDERS = {
    # Groq: production model, and Groq's named replacement for the shut-down Llama 3.3 70B.
    "groq": Provider("groq", "https://api.groq.com/openai/v1", "openai/gpt-oss-120b", "GROQ_API_KEY"),
    # Gemini: the OpenAI compatibility layer ("still in beta" per Google's docs); newest stable Flash.
    "gemini": Provider("gemini", "https://generativelanguage.googleapis.com/v1beta/openai", "gemini-3.8-flash",
                       "GEMINI_API_KEY", min_interval_seconds=13.0),  # 5/minute = one per 12 s, plus a margin
}

TEMPERATURE = 0  # repeatable answers, and a useful cache (Groq turns 0 into 1e-8)
REQUEST_TIMEOUT_SECONDS = 60.0
MAX_RETRIES = 2  # per call, for the statuses below and for timeouts (all share this budget)
RETRY_STATUSES = frozenset({429, 503, 504})  # rate limit; "high demand" / gateway timeout (seen live, Gemini)
MAX_RETRY_WAIT_SECONDS = 30.0
RATE_LIMIT_WAIT_SECONDS = 30.0  # after a 429 without Retry-After: a per-minute limit needs a long wait (5.6)
CACHE_DIR = Path(".llm_cache")  # git-ignored; delete it to clear the cache
MAX_ERROR_DETAIL = 200


class LLMError(Exception):
    """An LLM call failed. The message is one line with no key and no prompt text."""


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any] | None  # None if the model sent arguments that are not a JSON object
    raw_arguments: str
    # The provider's own tool-call object, sent back unchanged. Gemini puts a thought signature in it
    # (tool_calls[i].extra_content.google.thought_signature, seen live in 5.1) and rejects a tool result
    # without it: HTTP 400 "Function call is missing a thought_signature".
    raw: dict[str, Any] = field(default_factory=dict, compare=False, repr=False)


@dataclass(frozen=True)
class LLMReply:
    content: str | None
    tool_calls: tuple[ToolCall, ...] = ()

    def to_message(self) -> dict[str, Any]:
        """The assistant message to append to the conversation (OpenAI format)."""
        message: dict[str, Any] = {"role": "assistant", "content": self.content}
        if self.tool_calls:
            message["tool_calls"] = [
                {**call.raw, "id": call.id, "type": "function",
                 "function": {"name": call.name, "arguments": call.raw_arguments}}
                for call in self.tool_calls
            ]
        return message


def _parse_arguments(raw: str) -> dict[str, Any] | None:
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _tool_call(data: dict[str, Any], index: int) -> ToolCall:
    function = data["function"]
    raw = function.get("arguments")
    raw = raw if isinstance(raw, str) else json.dumps(raw)  # a provider may send an object instead of text
    return ToolCall(id=data.get("id") or f"call_{index}", name=function["name"], arguments=_parse_arguments(raw),
                    raw_arguments=raw, raw=dict(data))


def _reply_from_message(message: dict[str, Any]) -> LLMReply:
    calls = tuple(_tool_call(call, i) for i, call in enumerate(message.get("tool_calls") or []))
    content = message.get("content")
    return LLMReply(content=content if isinstance(content, str) else None, tool_calls=calls)


@dataclass
class LLM:
    provider: Provider
    model: str
    api_key: SecretStr = field(repr=False)
    cache_dir: Path | None = None  # None: no cache
    transport: httpx.AsyncBaseTransport | None = field(default=None, repr=False)  # tests pass a MockTransport
    calls: int = 0  # real API calls (5.6 shows this)
    cache_hits: int = 0
    tokens: int = 0  # prompt + completion tokens of real replies, from `usage` (5.3); cache hits add nothing
    rate_limits: dict[str, str] = field(default_factory=dict)  # x-ratelimit-limit-* of the last response
    _last_request: float | None = field(default=None, init=False, repr=False, compare=False)  # monotonic time

    async def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None) -> LLMReply:
        body: dict[str, Any] = {"model": self.model, "messages": messages, "temperature": TEMPERATURE}
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"

        key = self._cache_key(body)
        cached = self._read_cache(key)
        if cached is not None:
            self.cache_hits += 1
            return cached

        reply = _reply_from_message(await self._post(body))
        self._write_cache(key, reply)
        return reply

    # --- HTTP ---------------------------------------------------------------------------------------------

    async def _post(self, body: dict[str, Any]) -> dict[str, Any]:
        name = self.provider.name
        headers = {"Authorization": f"Bearer {self.api_key.get_secret_value()}"}
        async with httpx.AsyncClient(base_url=self.provider.base_url, timeout=REQUEST_TIMEOUT_SECONDS,
                                     transport=self.transport) as client:
            for attempt in range(MAX_RETRIES + 1):
                last_try = attempt == MAX_RETRIES
                await self._pace()
                self._last_request = monotonic()
                try:
                    response = await client.post("/chat/completions", json=body, headers=headers)
                except httpx.TimeoutException:
                    self.calls += 1  # the request reached the provider and may count against the limits
                    if last_try:
                        raise LLMError(f"{name} did not answer within {REQUEST_TIMEOUT_SECONDS:.0f}s "
                                       f"after {MAX_RETRIES} retries") from None
                    await self._wait(None, attempt, "timed out")
                    continue
                except httpx.HTTPError as exc:
                    raise LLMError(f"Could not reach {name} ({type(exc).__name__})") from None
                self.calls += 1
                self.rate_limits = {k: v for k, v in response.headers.items() if k.startswith("x-ratelimit-limit")}
                if response.status_code in RETRY_STATUSES and not last_try:
                    await self._wait(response, attempt, f"HTTP {response.status_code}")
                    continue
                message = self._message_from(response)
                self.tokens += _used_tokens(response)
                return message
        raise AssertionError("unreachable")  # the loop always returns or raises

    async def _pace(self) -> None:
        """Wait until min_interval_seconds have passed since the last request (retries included)."""
        if self._last_request is None or not self.provider.min_interval_seconds:
            return
        wait = self._last_request + self.provider.min_interval_seconds - monotonic()
        if wait > 0:
            logger.info("%s: waiting %.0fs between requests (rate limit)", self.provider.name, wait)
            await asyncio.sleep(wait)

    async def _wait(self, response: httpx.Response | None, attempt: int, reason: str) -> None:
        wait = _retry_wait(response, attempt)
        logger.warning("%s %s; retrying in %.0fs", self.provider.name, reason, wait)
        await asyncio.sleep(wait)

    def _message_from(self, response: httpx.Response) -> dict[str, Any]:
        name, status = self.provider.name, response.status_code
        if status in (401, 403):
            raise LLMError(f"{name} rejected the API key (HTTP {status}). Check {self.provider.key_setting} in .env.")
        if status == 429:
            raise LLMError(f"{name} rate limit reached (HTTP 429) after {MAX_RETRIES} retries; try again later")
        if status in RETRY_STATUSES:
            raise LLMError(f"{name} is unavailable (HTTP {status}) after {MAX_RETRIES} retries: "
                           f"{_error_detail(response)}")
        if status >= 400:
            raise LLMError(f"{name} refused the request (HTTP {status}): {_error_detail(response)}")
        try:
            message = response.json()["choices"][0]["message"]
            if not isinstance(message, dict):
                raise TypeError
            _reply_from_message(message)  # check the shape now, so a bad reply is never cached
        except (ValueError, LookupError, TypeError):
            raise LLMError(f"Unexpected reply from {name}") from None
        return message

    # --- cache ----------------------------------------------------------------------------------------------

    def _cache_key(self, body: dict[str, Any]) -> str:
        data = json.dumps({"provider": self.provider.name, **body}, sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(data.encode("utf-8")).hexdigest()

    def _read_cache(self, key: str) -> LLMReply | None:
        if self.cache_dir is None:
            return None
        path = self.cache_dir / f"{key}.json"
        if not path.is_file():
            return None
        try:
            return _reply_from_message(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError, LookupError, TypeError):
            logger.warning("Ignoring an unreadable LLM cache file (%s)", path.name)
            return None

    def _write_cache(self, key: str, reply: LLMReply) -> None:
        if self.cache_dir is None:
            return
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.cache_dir, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(reply.to_message(), file, ensure_ascii=False)
        os.replace(tmp, self.cache_dir / f"{key}.json")  # never a half-written file under the real name


def _used_tokens(response: httpx.Response) -> int:
    """prompt_tokens + completion_tokens from the reply's `usage` (OpenAI format); 0 if a provider leaves it out."""
    try:
        usage = response.json()["usage"]
        return int(usage.get("prompt_tokens") or 0) + int(usage.get("completion_tokens") or 0)
    except (ValueError, LookupError, TypeError, AttributeError):
        return 0


def _retry_wait(response: httpx.Response | None, attempt: int) -> float:
    """Retry-After if the provider sent one; else 30 s after a 429 (a per-minute limit), or 2 s then 4 s after a
    503/504/timeout. Never more than MAX_RETRY_WAIT_SECONDS."""
    try:
        wait = float(response.headers.get("retry-after", "") if response is not None else "")
    except ValueError:
        is_rate_limit = response is not None and response.status_code == 429
        wait = RATE_LIMIT_WAIT_SECONDS if is_rate_limit else 2.0 ** (attempt + 1)
    return min(max(wait, 0.0), MAX_RETRY_WAIT_SECONDS)


def _error_detail(response: httpx.Response) -> str:
    """The provider's own error message, one line and short (e.g. "model not found")."""
    try:
        data = response.json()
        error = data[0]["error"] if isinstance(data, list) else data["error"]  # Gemini can send a list
        detail = error["message"] if isinstance(error, dict) else str(error)
    except (ValueError, LookupError, TypeError):
        detail = "no details"
    detail = " ".join(str(detail).split())
    return detail[:MAX_ERROR_DETAIL] + ("..." if len(detail) > MAX_ERROR_DETAIL else "")


def create_llm(settings: Settings, provider: str | None = None, cache_dir: Path | None = CACHE_DIR,
               transport: httpx.AsyncBaseTransport | None = None) -> LLM:
    """The LLM chosen by LLM_PROVIDER (or `provider`), with LLM_MODEL or the provider's default model.

    Raises ConfigError if that provider's API key is missing. The cache is used only if LLM_CACHE is true.
    """
    chosen = PROVIDERS[provider or settings.llm_provider]
    key = settings.require(chosen.key_setting)
    model = settings.llm_model if settings.llm_model and provider in (None, settings.llm_provider) else None
    return LLM(provider=chosen, model=model or chosen.default_model, api_key=key,
               cache_dir=cache_dir.resolve() if (settings.llm_cache and cache_dir) else None, transport=transport)


# --- live demo (5.1): `uv run python -m reviewer.llm` --------------------------------------------------------

ADD_TOOL = {
    "type": "function",
    "function": {
        "name": "add",
        "description": "Add two integers.",
        "parameters": {"type": "object", "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}},
                       "required": ["a", "b"]},
    },
}


async def demo(settings: Settings, provider: str) -> None:
    """A tool-call round trip with a made-up tool. No repository code is sent."""
    llm = create_llm(settings, provider=provider, cache_dir=None)
    messages: list[dict[str, Any]] = [
        {"role": "user", "content": "Use the add tool to add 2 and 3. Then reply with only the result."}]
    first = await llm.chat(messages, tools=[ADD_TOOL])
    limits = dict(llm.rate_limits)
    print(f"{provider} {llm.model}")
    print(f"  tool calls: {[(c.name, c.arguments) for c in first.tool_calls]}")
    if not first.tool_calls:
        print(f"  no tool call; text: {first.content!r}")
        return
    call = first.tool_calls[0]
    result = (call.arguments or {}).get("a", 0) + (call.arguments or {}).get("b", 0)
    messages += [first.to_message(), {"role": "tool", "tool_call_id": call.id, "content": str(result)}]
    second = await llm.chat(messages, tools=[ADD_TOOL])
    print(f"  final answer: {second.content!r}")
    print(f"  API calls: {llm.calls}")
    print(f"  rate limits: {limits or 'no x-ratelimit-limit headers'}")


if __name__ == "__main__":
    import sys

    from reviewer.config import load_settings

    try:
        asyncio.run(demo(load_settings(), sys.argv[1] if len(sys.argv) > 1 else "groq"))
    except LLMError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
