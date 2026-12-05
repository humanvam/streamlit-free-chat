# Kilo 直连回归：只使用模拟 HTTP，不访问真实服务或 secrets。
import importlib
import json
import runpy
from io import BytesIO
from pathlib import Path
from threading import Event

import httpx
import pytest
import streamlit as st
from streamlit.testing.v1 import AppTest

import model_client


def test_configuration_has_no_backend_selection(monkeypatch):
    monkeypatch.setattr(model_client, "_read_secrets", lambda: {})
    assert set(model_client.get_config()) == {"ok", "base_url", "msg"}


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setattr(model_client, "_read_secrets", lambda: {})
    for name in ("KILO_BASE_URL", "SMOKE_MODEL"):
        monkeypatch.delenv(name, raising=False)
    cache = model_client._kilo_catalog
    if cache is not None:
        cache.clear()
    yield
    if cache is not None:
        cache.clear()


# 通过传输层注入响应，仍走真实 URL 拼接、请求组装和响应解析流程。
def make_client(handler):
    return importlib.import_module("kilo").build_client(
        "https://local.test/api/v1", transport=httpx.MockTransport(handler),
    )


def test_default_needs_no_configuration():
    cfg = model_client.get_config()
    assert cfg["ok"] and cfg["base_url"] == "https://ai-gateway.kilo.ai/api/v1"


def test_config_validation(monkeypatch):
    monkeypatch.setenv("KILO_BASE_URL", "https://user:pass@example.test/v1")
    assert not model_client.get_config()["ok"]


@pytest.mark.parametrize("body", [{}, {"data": []}, {"data": [{"id": "paid", "isFree": False}]}])
def test_bad_or_empty_listing(body):
    kilo = importlib.import_module("kilo")
    with make_client(lambda request: httpx.Response(200, json=body)) as client:
        with pytest.raises(kilo.KiloError):
            kilo.fetch_models(client)


def test_catalog_filter_and_refresh_share_snapshot(monkeypatch):
    calls = []

    def respond(request):
        calls.append(request)
        assert request.url.path == "/api/v1/models"
        assert "authorization" not in request.headers
        return httpx.Response(200, json={"data": [
            {"id": "plain", "isFree": True}, {"id": "plain", "isFree": True},
            {"id": "paid-free", "isFree": False}, {"id": "fake", "isFree": "true"},
        ]})

    with make_client(respond) as client:
        monkeypatch.setattr(model_client, "_build_kilo_client", lambda base: client)
        assert model_client.health(force=True)["ok"]
        assert model_client.list_models()["rows"] == [{"id": "plain", "owned_by": "kilo", "free": True}]
        assert len(calls) == 1
        assert model_client.list_models(force=True)["ok"] and len(calls) == 2


# 失败结果不能占住成功缓存，下一次显式查询应能重新访问目录。
def test_failed_catalog_is_not_cached(monkeypatch):
    calls = []

    def respond(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(503, json={"error": {}})
        return httpx.Response(200, json={"data": [{"id": "m", "isFree": True}]})

    with make_client(respond) as client:
        monkeypatch.setattr(model_client, "_build_kilo_client", lambda base: client)
        assert not model_client.list_models()["ok"]
        assert model_client.list_models()["ok"] and len(calls) == 2


# 同一次页面运行共享失败结果，用户点击刷新后才开启下一次目录查询。
def test_home_failed_catalog_is_requested_once_per_run(monkeypatch):
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(503, json={"error": {}})

    with make_client(respond) as client:
        monkeypatch.setattr(model_client, "_build_kilo_client", lambda base: client)
        app = AppTest.from_file(str(Path(__file__).resolve().parents[1] / "app.py")).run()
        assert not app.exception and app.chat_input[0].disabled
        assert len(calls) == 1
        next(b for b in app.sidebar.button if b.label == "刷新状态与模型").click().run()
        assert not app.exception and len(calls) == 2


@pytest.mark.parametrize(("ending", "error"), [
    ("[DONE]", None), ('{"choices":[{"delta":{},"finish_reason":"stop"}]}', None),
    ("", "提前结束"), ('{"choices":[{"finish_reason":"length"}]}', "输出上限"),
    ('{"choices":[{"finish_reason":"content_filter"}]}', "过滤"),
    ('{"choices":[{"finish_reason":"tool_calls"}]}', "工具"),
    ('{"error":{"status_code":429}}', "429"),
    ("invalid-json", "格式异常"),
])
def test_direct_stream_contract(monkeypatch, ending, error):
    kilo = importlib.import_module("kilo")
    wire = ('\ufeff: heartbeat\r\n\r\ndata: {"choices":[{"delta":{"content":"你好"}}]}\r\n\r\n'
            + (f"data: {ending}\r\n\r\n" if ending else "")).encode("utf-8")
    closed = []

    class Bytes(httpx.AsyncByteStream):
        async def __aiter__(self):
            for index in range(0, len(wire), 2):
                yield wire[index:index + 2]

        async def aclose(self):
            closed.append(True)

    def respond(request):
        assert request.url.path == "/api/v1/chat/completions"
        assert "authorization" not in request.headers
        body = json.loads(request.content)
        assert body["stream"] is True and body["max_tokens"] == 2048
        assert body["messages"] == [{"role": "user", "content": "q"}]
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Bytes())

    monkeypatch.setattr(model_client, "get_config", lambda: pytest.fail("工作线程不应再次读取配置"))
    with make_client(respond) as client:
        stream = model_client.stream_chat("m", [{"role": "user", "content": "q", "feedback_saved": True}], client=client)
        assert next(stream) == "你好"
        if error:
            with pytest.raises((model_client.ModelError, kilo.KiloError), match=error):
                list(stream)
        else:
            assert list(stream) == []
        assert closed and not client.is_closed


@pytest.mark.parametrize("cancel", [False, True])
def test_response_closed_on_cancel_or_generator_close(cancel):
    stop, closed = Event(), []

    class Bytes(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"choices":[{"delta":{"content":"first"}}]}\n\n'
            stop.set()
            yield b': heartbeat\n\n'
            pytest.fail("取消后不应继续读下一块")

        async def aclose(self):
            closed.append(True)

    with make_client(lambda request: httpx.Response(
        200, headers={"content-type": "text/event-stream"}, stream=Bytes(),
    )) as client:
        stream = model_client.stream_chat("m", [], client=client, stop_event=stop)
        assert next(stream) == "first"
        if cancel:
            assert list(stream) == []
        else:
            stream.close()
        assert closed and not client.is_closed


@pytest.mark.parametrize("status", [401, 403, 429, 503])
def test_http_errors_identify_kilo(status):
    kilo = importlib.import_module("kilo")
    with make_client(lambda request: httpx.Response(status, json={"error": {}})) as client:
        with pytest.raises(kilo.KiloError) as caught:
            list(model_client.stream_chat("m", [], client=client))
    text = model_client.friendly_error(caught.value)
    assert str(status) in text and "Kilo" in text


@pytest.mark.parametrize("content", ["PONG", ""])
def test_once_uses_direct_stream_and_json_fallback(monkeypatch, content):
    def respond(request):
        body = json.loads(request.content)
        assert body["stream"] is True and body["max_tokens"] == 16
        return httpx.Response(200, json={"choices": [
            {"finish_reason": "stop", "message": {"content": content}},
        ]})

    with make_client(respond) as client:
        monkeypatch.setattr(model_client, "get_client", lambda **kwargs: client)
        assert model_client.chat_once("m", [], max_tokens=16) == content


def test_network_timeout_is_kilo_error():
    kilo = importlib.import_module("kilo")

    def respond(request):
        raise httpx.ReadTimeout("mock", request=request)

    with make_client(respond) as client:
        with pytest.raises(kilo.KiloError, match="超时"):
            list(model_client.stream_chat("m", [], client=client))


def test_nontext_response_rejected():
    with make_client(lambda request: httpx.Response(200, json={"choices": [
        {"finish_reason": "stop", "message": {"content": ["not a string"]}},
    ]})) as client:
        with pytest.raises(model_client.ModelError, match="非文本"):
            list(model_client.stream_chat("m", [], client=client))


# 四个页面走真实公共路由和模拟 HTTP，确保不是只测了独立工具函数。
@pytest.mark.parametrize("filename", [
    "app.py", "pages/1_File_QA.py", "pages/2_Model_Compare.py", "pages/3_Feedback.py",
])
def test_pages_use_direct_client(monkeypatch, filename):
    requests = []

    def respond(request):
        requests.append(request)
        assert "authorization" not in request.headers
        if request.method == "GET":
            assert request.url.path == "/api/v1/models"
            return httpx.Response(200, json={"data": [
                {"id": "A", "isFree": True}, {"id": "B", "isFree": True},
            ]})
        assert request.url.path == "/api/v1/chat/completions"
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=(
            'data: {"choices":[{"delta":{"content":"测试回答"}}]}\n\n'
            'data: [DONE]\n\n'
        ).encode("utf-8"))

    upload = BytesIO("测试资料".encode("utf-8"))
    upload.size = len(upload.getvalue())
    monkeypatch.setattr(st, "file_uploader", lambda *args, **kwargs: upload)
    if filename.endswith("3_Feedback.py"):
        import streamlit_feedback
        monkeypatch.setattr(streamlit_feedback, "streamlit_feedback", lambda *args, **kwargs: None)
    with make_client(respond) as client:
        monkeypatch.setattr(model_client, "_build_kilo_client", lambda base: client)
        app = AppTest.from_file(str(Path(__file__).resolve().parents[1] / filename)).run()
        assert not app.exception
        if filename == "app.py":
            assert len(requests) == 1
            next(b for b in app.sidebar.button if b.label == "刷新状态与模型").click().run()
            assert len(requests) == 2
        if "1_File_QA" in filename:
            next(i for i in app.text_input if i.label == "你的问题").set_value("摘要")
            next(b for b in app.button if b.label == "提问").click().run()
        elif "2_Model_Compare" in filename:
            next(b for b in app.button if b.label == "开始对比").click().run()
        else:
            app.chat_input[0].set_value("你好").run()
        assert not app.exception
        assert any(m.value == "测试回答" for m in app.markdown)
        assert sum(r.method == "POST" for r in requests) == (2 if "2_Model_Compare" in filename else 1)
        assert not client.is_closed


def test_env_check_only_requires_runtime_dependencies(monkeypatch):
    script = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/check_env.py"))
    def find_spec(name):
        assert name in {"streamlit", "httpx", "streamlit_feedback"}
        return object()
    monkeypatch.setitem(script["main"].__globals__, "find_spec", find_spec)
    monkeypatch.setattr(model_client, "health", lambda **kwargs: {"ok": True, "ms": 1})
    assert script["main"]() == 0


def test_smoke_only_calls_selected_model(monkeypatch):
    script = runpy.run_path(str(Path(__file__).with_name("smoke_kilo.py")))
    monkeypatch.setattr(model_client, "list_models", lambda **kwargs: {
        "ok": True, "rows": [{"id": "A", "free": True}, {"id": "B", "free": True}],
    })
    calls = []
    monkeypatch.setattr(model_client, "chat_once", lambda model, messages: calls.append(model) or "PONG")
    monkeypatch.setenv("SMOKE_MODEL", "B")
    assert script["main"]() == 0 and calls == ["B"]
    monkeypatch.setenv("SMOKE_MODEL", "not-listed")
    assert script["main"]() == 1 and calls == ["B"]
