# 共享层单元测试：配置、健康检查、模型清单、消息裁剪、流解析和错误翻译。
import json
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from openai import OpenAI

import ofm


# 环境变量优先于 secrets；两者都没有时配置失败。
def test_config_priority_and_missing(monkeypatch):
    monkeypatch.setattr(ofm, "_read_secrets", lambda: {})
    monkeypatch.delenv("OFM_BASE_URL", raising=False)
    monkeypatch.delenv("OFM_API_KEY", raising=False)
    assert not ofm.get_config()["ok"] and ofm.get_client() is None
    monkeypatch.setenv("OFM_BASE_URL", "http://localhost:9/v1/")
    monkeypatch.setenv("OFM_API_KEY", "env-test")
    assert ofm.get_config()["base_url"] == "http://localhost:9/v1"
    monkeypatch.setattr(ofm, "_read_secrets", lambda: {"OFM_API_KEY": "file-test"})
    assert ofm.get_config()["api_key"] == "file-test"


# 首次失败不缓存；不同地址/Key 的模型清单互相隔离。
def test_catalog_recovers_and_isolates_config(monkeypatch):
    calls = []
    cfg = {"ok": True, "base_url": "http://localhost:9/v1", "api_key": "A"}
    monkeypatch.setattr(ofm, "get_config", lambda: cfg)

    def client(base, key):
        calls.append((base, key))
        if len(calls) == 1:
            raise ConnectionError()
        sdk = Mock()
        sdk.models.list.return_value.data = [SimpleNamespace(id=f"model-{key}", owned_by="kilo")]
        return sdk

    monkeypatch.setattr(ofm, "_build_client", client)
    ofm._catalog.clear()
    try:
        assert not ofm.list_models()["ok"]
        assert ofm.list_models()["rows"][0]["id"] == "model-A"
        assert ofm.list_models()["ok"] and len(calls) == 2
        cfg["api_key"] = "B"
        assert ofm.list_models()["rows"][0]["id"] == "model-B"
        cfg["base_url"] = "http://localhost:10/v1"
        assert ofm.list_models()["ok"] and len(calls) == 4
        assert ofm.list_models(force=True)["ok"] and len(calls) == 5
        cfg.update(base_url="http://localhost:9/v1", api_key="A")
        assert ofm.list_models()["rows"][0]["id"] == "model-A" and len(calls) == 5
    finally:
        ofm._catalog.clear()


# 健康检查必须识别非 JSON、非 OFM 服务和失败状态。
def test_health_validates_body_and_scopes_refresh(monkeypatch):
    cfg = {"ok": True, "base_url": "http://localhost:9/v1"}
    replies = iter([b"<html>hello</html>", b'{"ok":false}', b'{"ok":true,"service":"other"}',
                    b'{"ok":true,"service":"our-free-model-standalone"}', b'{"ok":true}'])
    calls = []

    def get(url, *, timeout):
        calls.append(url)
        return httpx.Response(200, request=httpx.Request("GET", url), content=next(replies))

    monkeypatch.setattr(ofm, "get_config", lambda: cfg)
    monkeypatch.setattr(httpx, "get", get)
    ofm._probe.clear()
    try:
        for expected in ("JSON", "未通过", "其他服务"):
            state = ofm.health()
            assert not state["ok"] and expected in state["msg"]
        assert ofm.health()["ok"]
        cfg["base_url"] = "http://localhost:10/v1"
        assert ofm.health(force=True)["ok"]
        cfg["base_url"] = "http://localhost:9/v1"
        assert ofm.health()["ok"] and len(calls) == 5
    finally:
        ofm._probe.clear()


# 免费标记的边界、owned_by 规则、去重和无 id 记录。
def test_labels_and_duplicates():
    rows = [{"id": mid} for mid in ("big-pickle", "deepseek-free", "vendor/free", "freedom-model", "big-pickle")]
    rows += [{"id": "plain", "owned_by": "opencode"}, {"id": "other", "owned_by": "not-kilo"}, {}]
    out = ofm.classify_models(rows)
    assert len(out) == 6
    assert {r["id"] for r in out if r["free"]} == {"big-pickle", "deepseek-free", "vendor/free", "plain"}


# 裁剪后要从 user 开始，不能留下孤立的 assistant 回复。
def test_trim_starts_at_a_question():
    roles = ["system", "user", "assistant", "user", "assistant", "user"]
    history = [{"role": role, "content": str(i)} for i, role in enumerate(roles)]
    assert ofm.trim_messages(history, 2) == [history[0], *history[3:]]
    assert ofm.trim_messages(history, 0) == [history[0]]


# 请求体只发送 role/content；提前关闭流也要释放连接。
def test_sdk_payload_and_early_stream_close(monkeypatch):
    bodies = []
    closed = []

    class Events(httpx.SyncByteStream):
        def __iter__(self):
            yield b'data: {"choices":[]}\n\n'
            yield b'data: {"choices":[{"index":0,"delta":{"content":"one"}}]}\n\n'
            yield b'data: [DONE]\n\n'

        def close(self):
            closed.append(True)

    def respond(request):
        body = json.loads(request.content)
        bodies.append(body)
        if body.get("stream"):
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Events())
        return httpx.Response(200,
                              json={"choices": [{"index": 0, "message": {"role": "assistant", "content": "PONG"}}]})

    messages = [{"role": "user", "content": "q1"},
                {"role": "assistant", "content": "a", "model": "old", "feedback_saved": True},
                {"role": "user", "content": "q"}]
    with OpenAI(base_url="http://local.test/v1", api_key="test", max_retries=0,
                http_client=httpx.Client(transport=httpx.MockTransport(respond))) as sdk:
        stream = ofm.stream_chat("new", messages, client=sdk)
        assert next(stream) == "one"
        stream.close()
        assert closed
        monkeypatch.setattr(ofm, "get_client", lambda **kwargs: sdk)
        assert ofm.chat_once("new", messages, max_tokens=16) == "PONG"
    assert all(body["messages"][1] == {"role": "assistant", "content": "a"} for body in bodies)
    assert "max_tokens" not in bodies[0] and bodies[1]["max_tokens"] == 16


# 流必须以 [DONE] 或 stop 结束；截断、过滤和错误都应失败。
@pytest.mark.parametrize(("ending", "error"), [
    ("[DONE]", None), ('{"choices":[{"finish_reason":"stop","delta":{}}]}', None),
    ("", "提前结束"), ('{"choices":[{"finish_reason":"length"}]}', "输出上限"),
    ('{"choices":[{"finish_reason":"content_filter"}]}', "过滤"),
    ('{"error":{"status_code":429,"message":"try later"}}', "429"),
])
def test_stream_requires_completion(ending, error):
    # UTF-8 多字节、CRLF、一个事件的多个 data 行，以及正文中的 Unicode 行分隔符。
    start = '\ufeff: heartbeat\r\n\r\ndata: {"choices":\r\ndata: [{"delta":{"content":"你\u2028好"}}]}\r\n\r\n'
    wire = (start + (f"data: {ending}\r\n\r\n" if ending else "")).encode("utf-8")

    class Bytes(httpx.SyncByteStream):
        def __iter__(self):
            for i in range(0, len(wire), 2):
                yield wire[i:i + 2]

    def respond(request):
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Bytes())

    with OpenAI(base_url="http://local.test/v1", api_key="test",
                http_client=httpx.Client(transport=httpx.MockTransport(respond))) as sdk:
        stream = ofm.stream_chat("m", [{"role": "user", "content": "q"}], client=sdk)
        assert next(stream) == "你\u2028好"
        if error:
            with pytest.raises(ofm.OFMError, match=error):
                list(stream)
        else:
            assert list(stream) == []


# 用户取消后不再读取下一段，并通过 close 释放响应。
def test_cancel_on_heartbeat_releases_response():
    stop, closed = Event(), Event()

    class Heartbeats(httpx.SyncByteStream):
        def __iter__(self):
            yield b'data: {"choices":[{"delta":{"content":"first"}}]}\n\n'
            stop.set()
            yield b': keepalive\n\n'
            pytest.fail("取消后仍在等下一段正文")

        def close(self):
            closed.set()

    def respond(request):
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Heartbeats())

    with OpenAI(base_url="http://local.test/v1", api_key="test",
                http_client=httpx.Client(transport=httpx.MockTransport(respond))) as sdk:
        assert list(ofm.stream_chat("m", [], client=sdk, stop_event=stop)) == ["first"]
        assert closed.is_set()


# 非流式回复只要 finish_reason 不是正常结束就报错。
def test_once_rejects_truncated_reply(monkeypatch):
    sdk = Mock()
    sdk.chat.completions.create.return_value.choices = [
        SimpleNamespace(finish_reason="length", message=SimpleNamespace(content="PONG"))]
    monkeypatch.setattr(ofm, "get_client", lambda **kw: sdk)
    with pytest.raises(ofm.OFMError, match="输出上限"):
        ofm.chat_once("m", [{"role": "user", "content": "q"}])


# 异常链中的状态码和网络错误要翻成对应中文提示。
@pytest.mark.parametrize(("error", "expected"), [
    (httpx.ReadTimeout("read"), "超时"), (ConnectionError(), "连不上"),
    (RuntimeError("Error code: 429"), "429"), (RuntimeError("HTTP 400"), "400"),
    (RuntimeError("HTTP 507"), "507"), (RuntimeError("request id 15002"), "模型调用失败"),
])
def test_wrapped_errors(error, expected):
    outer = RuntimeError("wrapper")
    outer.__cause__ = error
    assert expected in ofm.friendly_error(outer)
