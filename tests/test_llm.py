"""5.1: the swappable LLM, with httpx.MockTransport (no network)."""

import json
import logging

import httpx
import pytest

from reviewer import llm as llm_module
from reviewer.config import ConfigError, load_settings
from reviewer.llm import LLMError, LLMReply, ToolCall, create_llm

GROQ_KEY = "gsk_TESTONLY_groq_key_0123456789"
GEMINI_KEY = "AIzaTESTONLY_gemini_key_0123456789"
TOOL = {"type": "function", "function": {"name": "add", "description": "Add.",
                                         "parameters": {"type": "object", "properties": {}}}}
HELLO = [{"role": "user", "content": "hello"}]


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def clean_env(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)  # no .env here; the default cache folder would land in tmp_path
    for key in ("LLM_PROVIDER", "LLM_MODEL", "GROQ_API_KEY", "GEMINI_API_KEY", "LLM_CACHE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("GROQ_API_KEY", GROQ_KEY)
    monkeypatch.setenv("GEMINI_API_KEY", GEMINI_KEY)
    monkeypatch.setattr(llm_module.asyncio, "sleep", _no_sleep)
    monkeypatch.setattr(llm_module, "monotonic", lambda: _no_sleep.now)  # time moves only when we "sleep"


async def _no_sleep(seconds):
    _no_sleep.waits.append(seconds)
    _no_sleep.now += seconds


_no_sleep.waits = []
_no_sleep.now = 1000.0


def answer(message, status=200, headers=None):
    return httpx.Response(status, json={"choices": [{"message": message}]}, headers=headers or {})


class Server:
    """Records requests and answers from a list (or one answer for every request)."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests = []

    def __call__(self, request):
        self.requests.append(request)
        reply = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(reply, Exception):
            raise reply
        return reply

    def transport(self):
        return httpx.MockTransport(self)


def make(server, provider=None, cache_dir=None, **env):
    settings = load_settings(env_file=None)
    return create_llm(settings, provider=provider, cache_dir=cache_dir, transport=server.transport())


# --- factory: switching providers ---------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("provider, url, model, key", [
    ("groq", "https://api.groq.com/openai/v1/chat/completions", "openai/gpt-oss-120b", GROQ_KEY),
    ("gemini", "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions", "gemini-3.8-flash",
     GEMINI_KEY),
])
async def test_llm_provider_switches_url_model_and_key(monkeypatch, provider, url, model, key):
    monkeypatch.setenv("LLM_PROVIDER", provider)  # the one .env line
    server = Server(answer({"role": "assistant", "content": "hi"}))

    llm = make(server)
    reply = await llm.chat(HELLO)

    (request,) = server.requests
    assert (llm.provider.name, llm.model) == (provider, model)
    assert str(request.url) == url
    assert request.headers["authorization"] == f"Bearer {key}"
    assert json.loads(request.content) == {"model": model, "messages": HELLO, "temperature": 0}
    assert reply == LLMReply(content="hi")


def test_llm_model_overrides_the_default(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "qwen/qwen3.8-27b")

    assert make(Server(answer({}))).model == "qwen/qwen3.8-27b"


def test_llm_model_belongs_to_llm_provider_only(monkeypatch):
    # LLM_MODEL names a Groq model; asking for gemini explicitly must not send it to Google.
    monkeypatch.setenv("LLM_MODEL", "qwen/qwen3.8-27b")

    assert make(Server(answer({})), provider="gemini").model == "gemini-3.8-flash"


@pytest.mark.parametrize("provider, key", [("groq", "GROQ_API_KEY"), ("gemini", "GEMINI_API_KEY")])
def test_missing_key_is_a_config_error(monkeypatch, provider, key):
    monkeypatch.setenv("LLM_PROVIDER", provider)
    monkeypatch.delenv(key)

    with pytest.raises(ConfigError, match=f"Missing required setting: {key}"):
        make(Server(answer({})))


def test_key_is_not_in_repr():
    assert GROQ_KEY not in repr(make(Server(answer({}))))


# --- request and reply -------------------------------------------------------------------------------------


@pytest.mark.anyio
async def test_tools_are_sent_with_tool_choice_auto():
    server = Server(answer({"role": "assistant", "content": "ok"}))

    await make(server).chat(HELLO, tools=[TOOL])

    body = json.loads(server.requests[0].content)
    assert body["tools"] == [TOOL] and body["tool_choice"] == "auto"


@pytest.mark.anyio
async def test_tool_calls_are_parsed():
    server = Server(answer({"role": "assistant", "content": None, "tool_calls": [
        {"id": "c1", "type": "function", "function": {"name": "add", "arguments": '{"a": 2, "b": 3}'}},
        {"id": "c2", "type": "function", "function": {"name": "read_code", "arguments": '{"file": "x.py"}'}},
    ]}))

    reply = await make(server).chat(HELLO, tools=[TOOL])

    assert reply.content is None
    assert [(c.id, c.name, c.arguments) for c in reply.tool_calls] == [
        ("c1", "add", {"a": 2, "b": 3}), ("c2", "read_code", {"file": "x.py"})]


@pytest.mark.anyio
@pytest.mark.parametrize("raw", ['{"a": 2', "[1, 2]", "not json", ""])
async def test_broken_tool_arguments_are_kept_not_fatal(raw):
    server = Server(answer({"role": "assistant", "tool_calls": [
        {"id": "c1", "type": "function", "function": {"name": "add", "arguments": raw}}]}))

    (call,) = (await make(server).chat(HELLO, tools=[TOOL])).tool_calls

    assert call.arguments is None and call.raw_arguments == raw  # 5.3 can tell the model


@pytest.mark.anyio
async def test_arguments_sent_as_an_object_are_accepted():
    server = Server(answer({"role": "assistant", "tool_calls": [
        {"id": "c1", "type": "function", "function": {"name": "add", "arguments": {"a": 1}}}]}))

    (call,) = (await make(server).chat(HELLO)).tool_calls

    assert call.arguments == {"a": 1}


@pytest.mark.anyio
async def test_gemini_thought_signature_is_sent_back_unchanged():
    """Seen live in 5.1: without the signature Gemini rejects the tool result (HTTP 400)."""
    gemini_call = {"id": "f1", "type": "function", "function": {"name": "add", "arguments": '{"a":2,"b":3}'},
                   "extra_content": {"google": {"thought_signature": "SIG-opaque=="}}}
    server = Server(answer({"role": "assistant", "tool_calls": [gemini_call]}),
                    answer({"role": "assistant", "content": "5"}))
    llm = make(server, provider="gemini")

    first = await llm.chat(HELLO, tools=[TOOL])
    messages = HELLO + [first.to_message(), {"role": "tool", "tool_call_id": "f1", "content": "5"}]
    second = await llm.chat(messages, tools=[TOOL])

    sent = json.loads(server.requests[1].content)["messages"][1]
    assert sent == {"role": "assistant", "content": None, "tool_calls": [gemini_call]}
    assert second.content == "5"


def test_to_message_without_tool_calls():
    assert LLMReply(content="done").to_message() == {"role": "assistant", "content": "done"}


def test_tool_call_equality_ignores_the_raw_object():
    a = ToolCall(id="1", name="n", arguments={}, raw_arguments="{}", raw={"x": 1})
    assert a == ToolCall(id="1", name="n", arguments={}, raw_arguments="{}")


# --- errors ------------------------------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("status", [401, 403])
async def test_rejected_key(status):
    with pytest.raises(LLMError, match=rf"^groq rejected the API key \(HTTP {status}\)\. Check GROQ_API_KEY in \.env\.$"):
        await make(Server(httpx.Response(status, json={"error": {"message": "Invalid API Key"}}))).chat(HELLO)


@pytest.mark.anyio
async def test_429_is_retried_then_succeeds():
    _no_sleep.waits.clear()
    server = Server(httpx.Response(429, headers={"retry-after": "7"}),
                    httpx.Response(429, headers={"retry-after": "900"}),
                    answer({"role": "assistant", "content": "ok"}))
    llm = make(server)

    assert (await llm.chat(HELLO)).content == "ok"

    assert len(server.requests) == 3 and llm.calls == 3
    assert _no_sleep.waits == [7.0, 30.0]  # Retry-After, capped at 30 s


@pytest.mark.anyio
async def test_429_without_retry_after_backs_off():
    _no_sleep.waits.clear()
    server = Server(httpx.Response(429), httpx.Response(429), answer({"content": "ok"}))

    await make(server).chat(HELLO)

    assert _no_sleep.waits == [30.0, 30.0]  # a per-minute limit needs a long wait (5.6)


@pytest.mark.anyio
async def test_429_after_all_retries_is_an_error():
    server = Server(httpx.Response(429, headers={"retry-after": "1"}))

    with pytest.raises(LLMError, match=r"^groq rate limit reached \(HTTP 429\) after 2 retries; try again later$"):
        await make(server).chat(HELLO)
    assert len(server.requests) == 3


@pytest.mark.anyio
@pytest.mark.parametrize("response, message", [
    (httpx.Response(500, json={"error": {"message": "Internal error"}}),
     "gemini refused the request (HTTP 500): Internal error"),
    (httpx.Response(400, json=[{"error": {"message": "Function call is missing\na thought_signature"}}]),
     "gemini refused the request (HTTP 400): Function call is missing a thought_signature"),
    (httpx.Response(404, text="<html>not found</html>"), "gemini refused the request (HTTP 404): no details"),
    (httpx.Response(400, json={"error": {"message": "x" * 500}}),
     "gemini refused the request (HTTP 400): " + "x" * 200 + "..."),
])
async def test_other_http_errors_are_one_line(response, message):
    with pytest.raises(LLMError) as info:
        await make(Server(response), provider="gemini").chat(HELLO)

    assert str(info.value) == message


@pytest.mark.anyio
@pytest.mark.parametrize("error, message", [
    (httpx.ReadTimeout("slow"), "groq did not answer within 60s after 2 retries"),
    (httpx.ConnectError("dns"), "Could not reach groq (ConnectError)"),
])
async def test_network_errors(error, message):
    with pytest.raises(LLMError) as info:
        await make(Server(error)).chat(HELLO)

    assert str(info.value) == message


@pytest.mark.anyio
@pytest.mark.parametrize("body", [{}, {"choices": []}, {"choices": [{"message": "text"}]}, "not json",
                                  {"choices": [{"message": {"tool_calls": [{"id": "x"}]}}]}])
async def test_unexpected_reply(body):
    response = httpx.Response(200, text=body) if isinstance(body, str) else httpx.Response(200, json=body)

    with pytest.raises(LLMError, match="^Unexpected reply from groq$"):
        await make(Server(response)).chat(HELLO)


@pytest.mark.anyio
async def test_rate_limit_headers_are_kept():
    server = Server(answer({"content": "ok"}, headers={
        "x-ratelimit-limit-requests": "100", "x-ratelimit-limit-tokens": "8000",
        "x-ratelimit-remaining-tokens": "7990"}))
    llm = make(server)

    await llm.chat(HELLO)

    assert llm.rate_limits == {"x-ratelimit-limit-requests": "100", "x-ratelimit-limit-tokens": "8000"}


@pytest.mark.anyio
async def test_key_never_in_logs_or_errors(caplog):
    caplog.set_level(logging.DEBUG)
    server = Server(httpx.Response(429), httpx.Response(429), httpx.Response(401))

    with pytest.raises(LLMError) as info:
        await make(server).chat(HELLO)

    assert GROQ_KEY not in caplog.text and GROQ_KEY not in str(info.value)


# --- retries for 503/504 and timeouts (added in 5.1 after the live Gemini check) ------------------------------

HIGH_DEMAND = httpx.Response(503, json={"error": {"code": 503, "message": "This model is currently experiencing "
                                                                          "high demand."}})


@pytest.mark.anyio
@pytest.mark.parametrize("first", [HIGH_DEMAND, httpx.Response(504), httpx.ReadTimeout("slow"),
                                   httpx.ConnectTimeout("slow")])
async def test_unavailable_or_timeout_is_retried_then_succeeds(first):
    _no_sleep.waits.clear()
    server = Server(first, answer({"content": "ok"}))
    llm = make(server, provider="gemini")

    assert (await llm.chat(HELLO)).content == "ok"

    assert len(server.requests) == 2 and llm.calls == 2  # a timed-out request counts as a call
    assert _no_sleep.waits == [2.0, 11.0]  # retry wait, then Gemini's 13 s gap since the first request


@pytest.mark.anyio
async def test_503_retry_after_is_respected_and_capped():
    _no_sleep.waits.clear()
    server = Server(httpx.Response(503, headers={"retry-after": "5"}), httpx.Response(503, headers={"retry-after": "99"}),
                    answer({"content": "ok"}))

    await make(server, provider="gemini").chat(HELLO)

    assert _no_sleep.waits == [5.0, 8.0, 30.0]  # Retry-After, the rest of the 13 s gap, capped Retry-After


@pytest.mark.anyio
async def test_503_after_all_retries_is_one_line():
    server = Server(HIGH_DEMAND)
    llm = make(server, provider="gemini")

    with pytest.raises(LLMError) as info:
        await llm.chat(HELLO)

    assert str(info.value) == ("gemini is unavailable (HTTP 503) after 2 retries: This model is currently "
                               "experiencing high demand.")
    assert len(server.requests) == 3 and llm.calls == 3


@pytest.mark.anyio
async def test_timeouts_after_all_retries():
    _no_sleep.waits.clear()
    server = Server(httpx.ReadTimeout("slow"))
    llm = make(server, provider="gemini")

    with pytest.raises(LLMError, match=r"^gemini did not answer within 60s after 2 retries$"):
        await llm.chat(HELLO)

    assert len(server.requests) == 3 and llm.calls == 3
    assert _no_sleep.waits == [2.0, 11.0, 4.0, 9.0]


@pytest.mark.anyio
async def test_all_retry_reasons_share_one_budget():
    server = Server(httpx.Response(429), httpx.ReadTimeout("slow"), HIGH_DEMAND, answer({"content": "never"}))

    with pytest.raises(LLMError, match=r"HTTP 503\) after 2 retries"):
        await make(server, provider="gemini").chat(HELLO)

    assert len(server.requests) == 3  # at most 2 retries per call, whatever the reason


@pytest.mark.anyio
@pytest.mark.parametrize("status", [400, 404, 500, 502])
async def test_other_errors_are_not_retried(status):
    server = Server(httpx.Response(status))

    with pytest.raises(LLMError, match=rf"refused the request \(HTTP {status}\)"):
        await make(server).chat(HELLO)

    assert len(server.requests) == 1


@pytest.mark.anyio
async def test_connection_errors_are_not_retried():
    server = Server(httpx.ConnectError("dns"))

    with pytest.raises(LLMError, match="Could not reach groq"):
        await make(server).chat(HELLO)

    assert len(server.requests) == 1


# --- cache -------------------------------------------------------------------------------------------------


@pytest.mark.anyio
async def test_identical_call_is_answered_from_the_cache(tmp_path):
    server = Server(answer({"role": "assistant", "tool_calls": [
        {"id": "c1", "type": "function", "function": {"name": "add", "arguments": '{"a": 1}'},
         "extra_content": {"google": {"thought_signature": "S"}}}]}))
    llm = make(server, cache_dir=tmp_path / "cache")

    first = await llm.chat(HELLO, tools=[TOOL])
    second = await llm.chat(HELLO, tools=[TOOL])

    assert len(server.requests) == 1
    assert (llm.calls, llm.cache_hits) == (1, 1)
    assert second == first and second.to_message() == first.to_message()  # the signature survives the cache
    assert len(list((tmp_path / "cache").glob("*.json"))) == 1


@pytest.mark.anyio
async def test_a_new_llm_object_reads_the_same_cache(tmp_path):
    cache = tmp_path / "cache"
    await make(Server(answer({"content": "cached"})), cache_dir=cache).chat(HELLO)
    server = Server(answer({"content": "fresh"}))

    llm = make(server, cache_dir=cache)

    assert (await llm.chat(HELLO)).content == "cached" and server.requests == []


@pytest.mark.anyio
@pytest.mark.parametrize("change", [
    {"messages": [{"role": "user", "content": "hello!"}]},
    {"tools": [TOOL]},
    {"provider": "gemini"},
    {"model": "other-model"},
])
async def test_any_difference_misses_the_cache(tmp_path, monkeypatch, change):
    cache = tmp_path / "cache"
    await make(Server(answer({"content": "a"})), cache_dir=cache).chat(HELLO)
    if "model" in change:
        monkeypatch.setenv("LLM_MODEL", change["model"])
    server = Server(answer({"content": "b"}))

    llm = make(server, provider=change.get("provider"), cache_dir=cache)
    reply = await llm.chat(change.get("messages", HELLO), tools=change.get("tools"))

    assert reply.content == "b" and len(server.requests) == 1


@pytest.mark.anyio
async def test_different_tools_miss_the_cache(tmp_path):
    other = {"type": "function", "function": {"name": "read_code", "description": "Read.",
                                              "parameters": {"type": "object", "properties": {}}}}
    cache = tmp_path / "cache"
    await make(Server(answer({"content": "a"})), cache_dir=cache).chat(HELLO, tools=[TOOL])
    server = Server(answer({"content": "b"}))

    reply = await make(server, cache_dir=cache).chat(HELLO, tools=[other])

    assert reply.content == "b" and len(server.requests) == 1


@pytest.mark.anyio
async def test_llm_cache_false_always_calls_and_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_CACHE", "false")
    server = Server(answer({"content": "x"}))
    llm = make(server, cache_dir=tmp_path / "cache")

    await llm.chat(HELLO)
    await llm.chat(HELLO)

    assert (llm.calls, llm.cache_hits) == (2, 0)
    assert not (tmp_path / "cache").exists()


@pytest.mark.anyio
async def test_corrupt_cache_file_is_ignored(tmp_path, caplog):
    cache = tmp_path / "cache"
    llm = make(Server(answer({"content": "x"})), cache_dir=cache)
    await llm.chat(HELLO)
    (path,) = cache.glob("*.json")
    path.write_text("{ broken", encoding="utf-8")
    server = Server(answer({"content": "again"}))

    reply = await make(server, cache_dir=cache).chat(HELLO)

    assert reply.content == "again" and len(server.requests) == 1
    assert "Ignoring an unreadable LLM cache file" in caplog.text
    assert json.loads(path.read_text(encoding="utf-8"))["content"] == "again"  # rewritten


@pytest.mark.anyio
async def test_errors_are_never_cached(tmp_path):
    cache = tmp_path / "cache"
    with pytest.raises(LLMError):
        await make(Server(httpx.Response(200, json={})), cache_dir=cache).chat(HELLO)

    assert not cache.exists() or list(cache.iterdir()) == []


@pytest.mark.anyio
async def test_cache_files_never_hold_the_key(tmp_path):
    cache = tmp_path / "cache"
    await make(Server(answer({"content": "x"})), cache_dir=cache).chat(HELLO, tools=[TOOL])

    for path in cache.iterdir():
        text = path.read_text(encoding="utf-8")
        assert GROQ_KEY not in text and "authorization" not in text.lower()
    assert [p.suffix for p in cache.iterdir()] == [".json"]  # no leftover .tmp


def test_default_cache_folder_is_resolved_from_the_current_folder(tmp_path):
    llm = create_llm(load_settings(env_file=None))

    assert llm.cache_dir == tmp_path / ".llm_cache"


# --- token counter (5.3) ----------------------------------------------------------------------------------


@pytest.mark.anyio
async def test_tokens_add_up_from_usage_and_cache_hits_add_nothing(tmp_path):
    def with_usage(prompt, completion):
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "x"}}],
                                         "usage": {"prompt_tokens": prompt, "completion_tokens": completion,
                                                   "total_tokens": prompt + completion}})

    server = Server(with_usage(100, 20), with_usage(300, 5))
    llm = make(server, cache_dir=tmp_path / "cache")  # LLM_CACHE defaults to true

    await llm.chat(HELLO)
    await llm.chat(HELLO)  # cache hit
    await llm.chat([{"role": "user", "content": "other"}])

    assert (llm.calls, llm.cache_hits, llm.tokens) == (2, 1, 425)


@pytest.mark.anyio
async def test_missing_or_odd_usage_counts_zero():
    server = Server(answer({"role": "assistant", "content": "x"}),
                    httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "x"}}],
                                              "usage": "n/a"}))
    llm = make(server)

    await llm.chat(HELLO)
    await llm.chat(HELLO)

    assert llm.tokens == 0


# --- pacing (5.6) -----------------------------------------------------------------------------------------------


@pytest.mark.anyio
async def test_gemini_requests_are_at_least_13_seconds_apart():
    _no_sleep.waits.clear()
    llm = make(Server(answer({"content": "ok"})), provider="gemini")

    await llm.chat(HELLO)  # the first request waits for nothing
    _no_sleep.now += 5  # 5 s of other work (e.g. a tool call)
    await llm.chat([{"role": "user", "content": "two"}])
    _no_sleep.now += 20  # long enough already
    await llm.chat([{"role": "user", "content": "three"}])

    assert _no_sleep.waits == [8.0]


@pytest.mark.anyio
async def test_groq_is_not_paced():
    _no_sleep.waits.clear()
    llm = make(Server(answer({"content": "ok"})))

    await llm.chat(HELLO)
    await llm.chat([{"role": "user", "content": "two"}])

    assert _no_sleep.waits == []


@pytest.mark.anyio
async def test_cache_hits_are_not_paced(tmp_path):
    _no_sleep.waits.clear()
    llm = make(Server(answer({"content": "ok"})), provider="gemini", cache_dir=tmp_path / "cache")

    await llm.chat(HELLO)
    await llm.chat(HELLO)  # from the cache: no request, no wait

    assert (llm.calls, llm.cache_hits, _no_sleep.waits) == (1, 1, [])


def test_pacing_values():
    assert llm_module.PROVIDERS["gemini"].min_interval_seconds == 13.0  # under 5 requests per minute
    assert llm_module.PROVIDERS["groq"].min_interval_seconds == 0.0
