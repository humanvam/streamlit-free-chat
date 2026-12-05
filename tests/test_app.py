# 页面集成测试：用 AppTest 跑真实页面，并用假网关隔离网络和外部状态。
import json
import threading
from io import BytesIO
from pathlib import Path

import pytest
import streamlit as st
import streamlit_feedback
from streamlit.testing.v1 import AppTest

import feedback_store as store
import model_client

ROOT = Path(__file__).resolve().parents[1]


# 统一替换队列：页面只看到固定的两个免费模型和健康状态。
@pytest.fixture
def gateway(monkeypatch):
    rows = [{"id": mid, "owned_by": "kilo", "free": True} for mid in ("A-free", "B-free")]
    monkeypatch.setattr(model_client, "get_config", lambda: {
        "ok": True, "base_url": "https://local.test/api/v1", "msg": "",
    })
    monkeypatch.setattr(model_client, "list_models", lambda **kw: {"ok": True, "rows": rows, "msg": "", "ms": 4})
    monkeypatch.setattr(model_client, "health", lambda **kw: {"ok": True, "ms": 4, "msg": ""})
    monkeypatch.setattr(model_client, "get_client", lambda **kw: pytest.fail("意外请求真实客户端"))


# 启动指定页面；每个测试都从全新的 session 开始。
def page(name):
    return AppTest.from_file(str(ROOT / name), default_timeout=10).run()


# 配置无效时页面只显示错误，不抛异常。
def test_invalid_config(monkeypatch):
    monkeypatch.setattr(model_client, "get_config", lambda: {"ok": False, "msg": "KILO_BASE_URL 无效"})
    app = page("app.py")
    assert not app.exception and "KILO_BASE_URL 无效" in app.error[0].value


# 中途报错不写历史；完整回答才写入，并测试模型搜索无结果时禁用输入。
def test_chat_commits_only_complete_turns(gateway, monkeypatch):
    def stream(model, messages, temperature):
        yield "第一段"
        if messages[-1]["content"] == "中断":
            raise RuntimeError("HTTP 429")
        yield "第二段"

    monkeypatch.setattr(model_client, "stream_chat", stream)
    app = page("app.py")
    app.chat_input[0].set_value("中断").run()
    assert not app.exception and any("429" in e.value for e in app.error)
    assert app.session_state["messages"] == []
    app.chat_input[0].set_value("你好").run()
    assert not app.exception
    assert [m["content"] for m in app.session_state["messages"]] == ["你好", "第一段第二段"]
    app.sidebar.selectbox[0].select("B-free").run()
    app.sidebar.text_input[0].set_value("不存在的模型").run()
    assert not app.sidebar.selectbox and app.chat_input[0].disabled
    app.sidebar.text_input[0].set_value("").run()
    assert app.sidebar.selectbox[0].value == "B-free"


# 文件页：GB18030 解码、12000 字截断、2 MiB 上限。
def test_file_question_limits_and_encoding(gateway, monkeypatch):
    raw = ("资料" * 6001).encode("gb18030")
    upload = BytesIO(raw)
    upload.size = len(raw)
    monkeypatch.setattr(st, "file_uploader", lambda *a, **kw: upload)
    requests = []

    def stream(model, messages, temperature):
        requests.append(messages[-1]["content"])
        yield "文件回答"

    monkeypatch.setattr(model_client, "stream_chat", stream)
    app = page("pages/1_File_QA.py")
    assert any("12000" in item.value for item in app.warning)
    question = next(item for item in app.text_input if item.label == "你的问题")
    question.set_value("摘要")
    next(b for b in app.button if b.label == "提问").click().run()
    assert not app.exception and len(requests) == 1
    assert "摘要" in requests[0] and requests[0].endswith("资料" * 6000)
    assert "资料" * 6001 not in requests[0]
    upload.size = 2 * 1024 * 1024 + 1
    app.run()
    assert any("超过" in e.value for e in app.error) and len(requests) == 1


# 四种带 BOM 的 UTF-16/UTF-32 文件都要能正确读出正文。
@pytest.mark.parametrize(("codec", "bom"), [
    ("utf-16-le", b"\xff\xfe"), ("utf-16-be", b"\xfe\xff"),
    ("utf-32-le", b"\xff\xfe\x00\x00"), ("utf-32-be", b"\x00\x00\xfe\xff"),
])
def test_file_submits_bom_text(gateway, monkeypatch, codec, bom):
    document = "会议定在周三。"
    upload = BytesIO(bom + document.encode(codec))
    upload.size = len(upload.getvalue())
    monkeypatch.setattr(st, "file_uploader", lambda *a, **kw: upload)
    sent = []

    def stream(model, messages, temperature):
        sent.append(messages[-1]["content"])
        yield "周三"

    monkeypatch.setattr(model_client, "stream_chat", stream)
    app = page("pages/1_File_QA.py")
    next(item for item in app.text_input if item.label == "你的问题").set_value("日期")
    next(b for b in app.button if b.label == "提问").click().run()
    assert not app.exception and sent == [f"问题：日期\n\n资料：\n{document}"]


# 同一文件同一模型才保留旧答案；换模型或文件内容变空都不复用。
def test_file_failure_preserves_answer_only_for_same_source(gateway, monkeypatch):
    upload = BytesIO(b"first file")
    upload.size = len(upload.getvalue())
    monkeypatch.setattr(st, "file_uploader", lambda *a, **kw: upload)

    def stream(model, messages, temperature):
        if "再问" in messages[-1]["content"]:
            raise RuntimeError("HTTP 429")
        yield "上次的答案"

    monkeypatch.setattr(model_client, "stream_chat", stream)
    app = page("pages/1_File_QA.py")
    for question in ("初问", "再问"):
        next(i for i in app.text_input if i.label == "你的问题").set_value(question)
        next(b for b in app.button if b.label == "提问").click().run()
    assert not app.exception and any("429" in e.value for e in app.error)
    assert app.session_state["file_answer"][1:] == ("初问", "上次的答案")
    assert any("上次的答案" == m.value for m in app.markdown)
    app.sidebar.selectbox[0].select("B-free").run()
    assert all("上次的答案" != m.value for m in app.markdown)
    upload = BytesIO(b" " * 12_000 + b"x")
    upload.size = len(upload.getvalue())
    app.run()
    assert any("没有正文" in w.value for w in app.warning)
    assert all(b.label != "提问" for b in app.button)


# 两个模型应同时开始；一个失败不影响另一个的结果。
def test_compare_starts_together_and_isolates_errors(gateway, monkeypatch):
    barrier = threading.Barrier(2, timeout=4)
    client = object()
    monkeypatch.setattr(model_client, "get_client", lambda **kw: client)

    def stream(model, messages, **kwargs):
        assert kwargs["client"] is client
        barrier.wait()
        if model == "B-free":
            raise RuntimeError("HTTP 503")
        yield "对比回答"

    monkeypatch.setattr(model_client, "stream_chat", stream)
    app = page("pages/2_Model_Compare.py")
    next(b for b in app.button if b.label == "开始对比").click().run()
    assert not app.exception
    _, results = app.session_state["comparison"]
    assert results["A-free"]["text"] == "对比回答"
    assert 0 <= results["A-free"]["first"] <= results["A-free"]["total"]
    assert "503" in results["B-free"]["error"]


# 对比超时后应先通知取消，并在函数返回前让协作式工作线程完成清理。
def test_compare_deadline_releases_workers(gateway, monkeypatch):
    finished = []

    def stream(model, messages, *, client, stop_event):
        try:
            stop_event.wait(2)
            if False:
                yield ""
        finally:
            finished.append(model)

    monkeypatch.setattr(model_client, "stream_chat", stream)
    # 在真实 Streamlit 测试上下文内加载页面，避免裸执行表单污染其他用例。
    app = AppTest.from_string(
        "import runpy\nimport streamlit as st\n"
        f"namespace = runpy.run_path({str(ROOT / 'pages/2_Model_Compare.py')!r})\n"
        "st.session_state.test_results = namespace['compare'](['A', 'B'], 'q', object(), total_timeout=0.05)"
    ).run()
    assert not app.exception
    results = app.session_state["test_results"]
    assert sorted(finished) == ["A", "B"]
    assert all(row["error"] for row in results.values())


# 保存失败时保留待提交评分；重试成功后才真正落盘。
def test_feedback_retry_keeps_original_model(gateway, monkeypatch, tmp_path):
    def stream(*args):
        yield "回答"

    votes = {}
    monkeypatch.setattr(model_client, "stream_chat", stream)
    monkeypatch.setattr(streamlit_feedback, "streamlit_feedback", lambda *a, key, **kw: votes.pop(key, None))
    blocked = tmp_path / "blocked"
    blocked.touch()
    monkeypatch.setattr(store, "PATH", blocked / "log.jsonl")
    app = page("pages/3_Feedback.py")
    app.chat_input[0].set_value("原问题").run()
    app.sidebar.selectbox[0].select("B-free").run()
    votes["fb_0_1"] = {"score": "👍", "text": "准确"}
    app.run()
    assert not app.exception and any("尚未保存" in item.value for item in app.error)
    monkeypatch.setattr(store, "PATH", tmp_path / "ok.jsonl")
    app.run()  # 普通重跑保留待保存状态；只有点击重试才写入。
    assert not store.PATH.exists() and app.session_state["fb_messages"][1]["pending_rating"]["score"] == "👍"
    next(b for b in app.button if b.label == "重试保存").click().run()
    app.run()
    assert not app.exception and len(store.recent()) == 1
    row = store.recent()[0]
    assert (row["model"], row["question"], row["answer"], row["score"]) == ("A-free", "原问题", "回答", "👍")


# 日志尾部有坏行时，新记录仍可追加，读取只返回最近 20 条。
def test_feedback_log_survives_broken_tail(monkeypatch, tmp_path):
    log = tmp_path / "log.jsonl"
    monkeypatch.setattr(store, "PATH", log)
    log.write_bytes(b'null\n[1]\n\xff\n{"unfinished":')
    for i in range(22):
        store.append_feedback("A", str(i), "a", {"score": "👍"})
    assert [row["question"] for row in store.recent()] == [str(i) for i in range(21, 1, -1)]
    assert json.loads(log.read_bytes().splitlines()[-1])["question"] == "21"


# 两个聊天页都应分页显示、导出完整历史，并在清空后移除分页控件。
@pytest.mark.parametrize(("filename", "history_key"), [
    ("app.py", "messages"), ("pages/3_Feedback.py", "fb_messages"),
])
def test_history_pagination_export_and_clear(gateway, monkeypatch, filename, history_key):
    exports, feedback_keys = [], []
    monkeypatch.setattr(st.sidebar, "download_button", lambda label, data, **kw: exports.append(data))
    monkeypatch.setattr(streamlit_feedback, "streamlit_feedback",
                        lambda *args, key, **kw: feedback_keys.append(key))
    history = [message for i in range(25) for message in (
        {"role": "user", "content": f"q{i}"},
        {"role": "assistant", "content": f"a{i}", "model": "A-free"},
    )]
    app = page(filename)
    app.session_state[history_key] = history
    app.run()
    assert not app.exception and len(app.chat_message) == 40
    assert app.markdown[0].value == "q5"
    assert json.loads(exports[-1]) == history
    if filename != "app.py":
        assert feedback_keys == [f"fb_0_{i}" for i in range(11, 50, 2)]
    app.sidebar.number_input[0].set_value(2).run()
    assert not app.exception and len(app.chat_message) == 10
    assert app.markdown[0].value == "q0"
    next(b for b in app.sidebar.button if b.label == "清空对话").click().run()
    assert not app.exception and app.session_state[history_key] == []
    assert not app.sidebar.number_input


@pytest.mark.parametrize(("filename", "history_key"), [
    ("app.py", "messages"), ("pages/3_Feedback.py", "fb_messages"),
])
def test_history_turn_limit_disables_chat_without_deleting(gateway, monkeypatch, filename, history_key):
    # 达到 100 轮只禁止继续输入，不能为了释放容量而丢掉已保存的记录。
    monkeypatch.setattr(streamlit_feedback, "streamlit_feedback", lambda *args, **kw: None)
    history = [{"role": role, "content": "x"} for _ in range(100) for role in ("user", "assistant")]
    app = page(filename)
    app.session_state[history_key] = history
    app.run()
    assert not app.exception and app.chat_input[0].disabled
    assert len(app.session_state[history_key]) == 200


# 旧历史尚未满，但加上新问题就超限时，应提示导出而不调用模型。
def test_history_char_limit_rejects_question_before_request(gateway, monkeypatch):
    monkeypatch.setattr(model_client, "stream_chat", lambda *args: pytest.fail("历史已满，不应请求"))
    app = page("app.py")
    history = [{"role": "user", "content": "q"}, {"role": "assistant", "content": "a" * 239_998}]
    app.session_state["messages"] = history
    app.run()
    app.chat_input[0].set_value("qq").run()
    assert not app.exception and app.session_state["messages"] == history
    assert any("导出" in w.value for w in app.warning)


# 问题能放入、回答放不下时，旧历史保持完整，并明确告知新回答没有保存。
def test_history_does_not_commit_answer_exceeding_capacity(gateway, monkeypatch):
    def stream(*args):
        yield "a" * 20

    monkeypatch.setattr(model_client, "stream_chat", stream)
    app = page("app.py")
    history = [{"role": "user", "content": "q"}, {"role": "assistant", "content": "a" * 239_989}]
    app.session_state["messages"] = history
    app.run()
    app.chat_input[0].set_value("q").run()
    assert not app.exception and len(app.session_state["messages"]) == 2
    assert any("未写入历史" in w.value for w in app.warning)
