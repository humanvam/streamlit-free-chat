# 共享层单元测试：配置优先级、缓存隔离、消息裁剪、流解析和错误翻译。
import httpx
import pytest

import kilo
import model_client


# 隔离本机配置与目录缓存，避免测试顺序和开发环境影响结果。
@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setattr(model_client, "_read_secrets", lambda: {})
    monkeypatch.delenv("KILO_BASE_URL", raising=False)
    model_client._kilo_catalog.clear()
    yield
    model_client._kilo_catalog.clear()


def test_config_priority_and_invalid(monkeypatch):
    assert model_client.get_config()["base_url"] == kilo.BASE_URL
    monkeypatch.setenv("KILO_BASE_URL", "https://env.test/v1/")
    assert model_client.get_config()["base_url"] == "https://env.test/v1"
    monkeypatch.setattr(model_client, "_read_secrets", lambda: {"KILO_BASE_URL": "https://file.test/v1"})
    assert model_client.get_config()["base_url"] == "https://file.test/v1"
    monkeypatch.setattr(model_client, "_read_secrets", lambda: {"KILO_BASE_URL": 123})
    assert not model_client.get_config()["ok"] and model_client.get_client() is None
    with pytest.raises(model_client.ModelError, match="字符串"):
        model_client.get_client(required=True)


# 不同网关地址各自缓存，切回旧地址时仍可复用对应快照。
def test_catalog_isolates_addresses(monkeypatch):
    calls = []
    cfg = {"ok": True, "base_url": "https://a.test/v1", "msg": ""}
    monkeypatch.setattr(model_client, "get_config", lambda: cfg)
    monkeypatch.setattr(model_client, "_build_kilo_client", lambda base: base)

    def fetch(base):
        calls.append(base)
        return {"rows": [{"id": base, "free": True}], "ms": 1, "checked_at": 0}

    monkeypatch.setattr(kilo, "fetch_models", fetch)
    assert model_client.list_models()["rows"][0]["id"] == "https://a.test/v1"
    cfg["base_url"] = "https://b.test/v1"
    assert model_client.health(force=True)["ok"]
    cfg["base_url"] = "https://a.test/v1"
    assert model_client.list_models()["ok"] and len(calls) == 2


# 裁剪后要从 user 开始，不能留下孤立的 assistant 回复。
def test_trim_starts_at_a_question():
    roles = ["system", "user", "assistant", "user", "assistant", "user"]
    history = [{"role": role, "content": str(i)} for i, role in enumerate(roles)]
    assert model_client.trim_messages(history, 2) == [history[0], *history[3:]]
    assert model_client.trim_messages(history, 0) == [history[0]]


# 缩小预算触发边界：必须整轮移除旧问答，并始终保留系统提示。
def test_context_budget_drops_whole_turns_and_preserves_system():
    messages = [
        {"role": "system", "content": "s"},
        {"role": "user", "content": "old"},
        {"role": "assistant", "content": "answer"},
        {"role": "user", "content": "new"},
        {"role": "assistant", "content": "yes"},
        {"role": "user", "content": "q"},
    ]
    assert model_client.trim_messages(messages, max_chars=8) == [messages[0], *messages[3:]]
    assert model_client.trim_messages(messages, max_chars=7) == [messages[0], messages[-1]]


# 最新问题本身超限时直接报错，连客户端查询也不应发生。
def test_oversize_question_is_rejected_before_client_lookup(monkeypatch):
    monkeypatch.setattr(model_client, "get_client", lambda **kw: pytest.fail("不应联网"))
    with pytest.raises(model_client.ModelError, match="过长"):
        list(model_client.stream_chat("m", [{"role": "user", "content": "x" * 24_001}]))


# 最终请求要落实输入裁剪和默认输出限额，同时允许调用方指定输出限额。
def test_request_applies_budget_and_output_limit():
    messages = [{"role": "user", "content": "x" * 20_000},
                {"role": "assistant", "content": "y" * 10_000},
                {"role": "user", "content": "latest"}]
    params = model_client._request("m", messages, 0.7, None)
    assert params["messages"] == [messages[-1]]
    assert params["max_tokens"] == 2048
    assert model_client._request("m", messages, 0.7, 16)["max_tokens"] == 16


# UTF-8 多字节、CRLF、一个事件的多个 data 行，以及正文中的 Unicode 行分隔符。
def test_multiline_sse_and_unicode():
    text = '\ufeff: heartbeat\r\n\r\ndata: {"choices":\r\ndata: [{"delta":{"content":"你\u2028好"}}]}\r\n\r\ndata: [DONE]\r\n\r\n'
    wire = text.encode("utf-8")

    class Bytes(httpx.AsyncByteStream):
        async def __aiter__(self):
            for index in range(0, len(wire), 2):
                yield wire[index:index + 2]

    transport = httpx.MockTransport(lambda request: httpx.Response(
        200, headers={"content-type": "text/event-stream"}, stream=Bytes(),
    ))
    with kilo.build_client("https://local.test/v1", transport=transport) as client:
        assert list(model_client.stream_chat("m", [], client=client)) == ["你\u2028好"]


def test_once_rejects_truncated_reply(monkeypatch):
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"choices": [
        {"finish_reason": "length", "message": {"content": "PONG"}},
    ]}))
    with kilo.build_client("https://local.test/v1", transport=transport) as client:
        monkeypatch.setattr(model_client, "get_client", lambda **kw: client)
        with pytest.raises(model_client.ModelError, match="输出上限"):
            model_client.chat_once("m", [{"role": "user", "content": "q"}])


# 异常链中的状态码和网络错误要翻成对应中文提示。
@pytest.mark.parametrize(("error", "expected"), [
    (httpx.ReadTimeout("read"), "超时"), (ConnectionError(), "连不上"),
    (RuntimeError("Error code: 429"), "429"), (RuntimeError("HTTP 400"), "400"),
    (RuntimeError("HTTP 507"), "507"), (RuntimeError("request id 15002"), "模型调用失败"),
])
def test_wrapped_errors(error, expected):
    outer = RuntimeError("wrapper")
    outer.__cause__ = error
    assert expected in model_client.friendly_error(outer)
