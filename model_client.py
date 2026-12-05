# 模型适配层：只连接 Kilo，集中处理配置、缓存和响应解析。
import json
import os
import re
from codecs import getincrementaldecoder
from io import IncrementalNewlineDecoder
from itertools import chain
from urllib.parse import urlsplit

import httpx
import streamlit as st

import kilo

# 从上游异常文字中提取 HTTP 4xx/5xx 状态码。
HTTP_CODE = re.compile(r"\b(?:error code|status(?: code)?|http)\s*[:=]?\s*([45]\d\d)\b", re.I)


class ModelError(RuntimeError):
    """由本模块产生、可以直接显示给用户的提示。"""


# 读取 Streamlit secrets；没有文件时按“未配置”处理。
def _read_secrets():
    try:
        return dict(st.secrets)
    except FileNotFoundError as exc:
        # Streamlit 也可能用此异常包装 TOML 语法错误。
        if isinstance(exc.__cause__ or exc.__context__, (TypeError, ValueError)):
            raise
        return {}


# 只读取可选的 KILO_BASE_URL；secrets 优先于环境变量，没有配置则用默认地址。
def get_config():
    invalid = {"ok": False, "base_url": None}
    try:
        secrets = _read_secrets()
    except Exception:
        return {**invalid, "msg": "无法读取 Streamlit secrets，请检查 TOML 语法和文件权限。"}
    raw = secrets.get("KILO_BASE_URL")
    if raw is None or raw == "":
        raw = os.getenv("KILO_BASE_URL", kilo.BASE_URL)
    if not isinstance(raw, str):
        return {**invalid, "msg": "KILO_BASE_URL 必须是字符串。"}
    base = raw.strip().rstrip("/")
    # 只接受 HTTP(S)、带主机名、无账号密码/查询/片段，并以 /v1 结尾的地址。
    try:
        url = urlsplit(base)
        valid = (
            url.scheme in {"http", "https"} and bool(url.hostname) and url.port != 0
            and url.username is None and url.password is None
            and not url.query and not url.fragment and url.path.endswith("/v1")
        )
    except ValueError:
        valid = False
    if not valid:
        return {**invalid, "msg": "KILO_BASE_URL 需要含主机名和 /v1 的 HTTP(S) 地址，不能包含凭据、查询或片段。"}
    return {"ok": True, "base_url": base, "msg": ""}


# Kilo 不带 Key；目录检查和模型选择复用同一个成功快照。
@st.cache_resource(show_spinner=False)
def _build_kilo_client(base_url):
    return kilo.build_client(base_url)


@st.cache_data(ttl=300, show_spinner=False)
def _kilo_catalog(base_url):
    return kilo.fetch_models(_build_kilo_client(base_url))


# 页面只需要“有客户端就用”；缺少配置且 required=False 时返回 None。
def get_client(*, required=False):
    cfg = get_config()
    if cfg["ok"]:
        return _build_kilo_client(cfg["base_url"])
    if required:
        raise ModelError(cfg["msg"])
    return None


# 沿异常链找最具体的原因，再翻译成用户能理解的提示。
def friendly_error(exc):
    chain = []
    current = exc
    while current is not None and all(current is not item for item in chain):
        chain.append(current)
        current = current.__cause__ or current.__context__
    for item in chain:
        if isinstance(item, (ModelError, kilo.KiloError)):
            return str(item)
    codes = {400: "参数被模型拒绝", 401: "Kilo 拒绝了鉴权，匿名调用可能已不可用",
             403: "无权使用该模型", 404: "模型或接口不存在，请刷新清单",
             429: "免费车道限流，请稍后重试或换模型"}
    # 状态码可能藏在异常属性、response 对象或异常文字里。
    status = None
    for item in chain:
        status = getattr(item, "status_code", None)
        if status is None:
            status = getattr(getattr(item, "response", None), "status_code", None)
        if isinstance(status, int):
            break
        status = None
    if status is None:
        for item in chain:
            match = HTTP_CODE.search(str(item))
            if match:
                status = int(match[1])
                break
    if status is not None:
        message = codes.get(status, "上游服务暂不可用" if 500 <= status < 600 else "Kilo 请求失败")
        return f"{message}（HTTP {status}）。"
    # 没有状态码时，再按异常类型区分超时、断流和连接失败。
    if any(isinstance(item, (TimeoutError, httpx.TimeoutException)) for item in chain):
        return "请求超时，请缩短上下文或稍后重试。"
    if any(isinstance(item, (httpx.RemoteProtocolError, httpx.ReadError)) for item in chain):
        return "读取模型服务响应时连接中断，请重试。"
    if any(isinstance(item, (ConnectionError, httpx.NetworkError)) for item in chain):
        return "连不上 Kilo，请检查地址和网络。"
    return "模型调用失败，请检查 Kilo 的服务状态。"


# 给页面用的健康状态：统一返回 ok、msg 和耗时。
def health(force=False):
    cfg = get_config()
    if not cfg["ok"]:
        return {"ok": False, "msg": cfg["msg"], "ms": None}
    try:
        if force:
            _kilo_catalog.clear(cfg["base_url"])
        snapshot = _kilo_catalog(cfg["base_url"])
        return {
            "ok": True, "msg": "目录可读取，不代表模型推理已通过",
            "ms": snapshot["ms"], "checked_at": snapshot["checked_at"],
        }
    except Exception as exc:
        return {"ok": False, "msg": friendly_error(exc), "ms": None}


# 对外统一返回 {ok, rows, msg}，页面不用自己处理异常。
def list_models(force=False):
    cfg = get_config()
    if not cfg["ok"]:
        return {"ok": False, "rows": [], "msg": cfg["msg"]}
    try:
        if force:
            _kilo_catalog.clear(cfg["base_url"])
        rows = _kilo_catalog(cfg["base_url"])["rows"]
        return {"ok": True, "rows": rows, "msg": ""}
    except Exception as exc:
        return {"ok": False, "rows": [], "msg": friendly_error(exc)}


# 只保留 system 和最近 max_turns 个用户轮次，避免上下文无限增长。
def trim_messages(messages, max_turns=20):
    """一轮从 user 开始，待回答的问题也占一轮。"""
    try:
        max_turns = int(max_turns)
    except (TypeError, ValueError):
        max_turns = 20
    system = [m for m in messages if m["role"] == "system"]
    starts = [i for i, m in enumerate(messages) if m["role"] == "user"]
    if max_turns <= 0 or not starts:
        return system
    start = starts[max(0, len(starts) - max_turns)]
    return system + [m for m in messages[start:] if m["role"] in {"user", "assistant"}]


# 组装 Kilo 聊天请求；可选的 max_tokens 只在传入时发送。
def _request(model, messages, temperature, max_tokens):
    # 评分、模型归属等只供页面使用。网关接收文本消息的两个协议字段。
    wire = [{"role": m["role"], "content": m["content"]} for m in messages]
    params = {"model": model, "messages": wire, "temperature": temperature}
    if max_tokens is not None:
        params["max_tokens"] = max_tokens
    return params


# 只接受正常结束；截断、过滤、工具调用都提示用户。
def _check_finish(reason):
    if reason in (None, "stop"):
        return
    if reason == "length":
        raise ModelError("回答达到输出上限，正文不完整，请缩短问题后重试。")
    if reason == "content_filter":
        raise ModelError("上游内容过滤中止了回答。")
    if reason in ("tool_calls", "function_call"):
        raise ModelError("模型请求调用工具，当前页面只支持文本回答。")
    raise ModelError("模型服务返回了未识别的结束原因，请检查响应协议。")


# 非字符串正文（如图片或工具参数）当前页面不能展示。
def _text_content(value):
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ModelError("模型返回了非文本正文，请换一个文本模型。")
    return value


# 返回完整回答：汇总同一条 Kilo 流式请求，沿用完整性校验。
def chat_once(model, messages, temperature=0.7, max_tokens=None):
    return "".join(stream_chat(model, messages, temperature, max_tokens))


# 逐块解析 SSE，保留事件边界和结束标记。
def _sse_events(chunks, stop_event):
    """按 SSE 空行组帧。UTF-8 字符和 CRLF 都可能跨网络分块。"""
    decoder = IncrementalNewlineDecoder(getincrementaldecoder("utf-8-sig")(), translate=True)
    tail, kind, data = "", "message", []
    for chunk in chain(chunks, (None,)):
        if stop_event is not None and stop_event.is_set():
            return
        lines = (tail + decoder.decode(chunk or b"", final=chunk is None)).split("\n")
        tail = lines.pop()
        # 空行代表一帧结束；event 和 data 可以跨多个网络块。
        for line in lines:
            if not line:
                if data:
                    yield kind, "\n".join(data)
                kind, data = "message", []
            else:
                field, _, value = line.partition(":")
                if field == "data":
                    data.append(value.removeprefix(" "))
                elif field == "event":
                    kind = value.removeprefix(" ")


# 校验一帧的结构和错误，再取出正文所在的 choice。
def _payload_choice(body, kind="message"):
    if not isinstance(body, dict):
        raise ModelError("模型服务响应应为 JSON 对象。")
    if kind == "error" or "error" in body:
        detail = body.get("error", body)
        status = (detail.get("status_code") or detail.get("status") or detail.get("code")) if isinstance(detail, dict) else None
        raise kilo.KiloError(kilo.error_message(status, body))
    choices = body.get("choices", [])
    if not isinstance(choices, list):
        raise ModelError("模型服务 choices 字段格式异常。")
    if not choices:
        return None
    if not isinstance(choices[0], dict):
        raise ModelError("模型服务 choice 字段格式异常。")
    return choices[0]


# 共用 SSE 解析；Kilo 也允许返回带 stop 的完整 JSON 文本回答。
def _stream_text(response, stop_event):
    mime = response.headers.get("content-type", "").partition(";")[0].strip().lower()
    if mime == "application/json":
        raw = response.read()
        if stop_event is not None and stop_event.is_set():
            return
        try:
            body = json.loads(raw)
        except ValueError:
            raise ModelError("Kilo 返回了无效 JSON。") from None
        choice = _payload_choice(body)
        if choice is None:
            raise ModelError("Kilo 没有返回完整回答。")
        reason = choice.get("finish_reason")
        _check_finish(reason)
        if reason != "stop":
            raise ModelError("Kilo JSON 响应未确认正常结束。")
        message = choice.get("message") or {}
        if not isinstance(message, dict):
            raise ModelError("Kilo message 字段格式异常。")
        if message.get("tool_calls") or message.get("function_call"):
            raise ModelError("模型请求调用工具，当前页面只支持文本回答。")
        text = _text_content(message.get("content"))
        if text:
            yield text
        return
    # 非 SSE 仅在上面的 Kilo 完整 JSON 分支处理，其他类型明确报错。
    if mime != "text/event-stream":
        raise ModelError("模型服务没有返回受支持的 SSE 流，请核对接口。")
    finished = False
    for kind, data in _sse_events(response.iter_bytes(), stop_event):
        if stop_event is not None and stop_event.is_set():
            return
        if kind != "error" and data.strip() == "[DONE]":
            return
        # 心跳帧不含正文，直接跳过。
        if kind == "ping" or (not data and kind != "error"):
            continue
        try:
            body = json.loads(data)
        except ValueError:
            raise ModelError("模型服务流式数据格式异常，请重试。") from None
        choice = _payload_choice(body, kind)
        # 没有 choices 的帧可能只带 usage，不影响正文。
        if choice is None:
            continue  # 例如只携带 usage 的帧
        reason = choice.get("finish_reason")
        _check_finish(reason)
        finished = finished or reason == "stop"
        delta = choice.get("delta") or {}
        if not isinstance(delta, dict):
            raise ModelError("模型服务 delta 字段格式异常。")
        if delta.get("tool_calls") or delta.get("function_call"):
            raise ModelError("模型请求调用工具，当前页面只支持文本回答。")
        text = _text_content(delta.get("content"))
        if text:
            yield text
    # 正常结束或用户取消；否则说明连接提前断了。
    if not finished and not (stop_event is not None and stop_event.is_set()):
        raise ModelError("流提前结束，收到的正文不完整，请重试。")


# 流式请求：逐段返回文字，并确认收到正常结束标记。
def stream_chat(model, messages, temperature=0.7, max_tokens=None, *, client=None, stop_event=None):
    if stop_event is not None and stop_event.is_set():
        return
    if client is None:
        client = get_client(required=True)
    params = _request(model, messages, temperature, max_tokens)
    with kilo.stream_response(client, params) as response:
        yield from _stream_text(response, stop_event)


# 在侧边栏渲染搜索框和模型下拉框，并记住上次选择。
def model_selector(key, force=False):
    result = list_models(force=force)
    if not result["ok"]:
        st.sidebar.error(result["msg"])
        return None
    query = st.sidebar.text_input("搜索模型", key=f"_{key}_query").strip().casefold()
    labels = {row["id"]: f"[免费] {row['id']}" for row in result["rows"]}
    choices = [mid for mid, label in labels.items() if query in label.casefold()]
    if not choices:
        st.sidebar.info("没有匹配的模型，请修改搜索词。")
        return None
    # 搜索只过滤显示项；当前选择不在结果里时回退到第一个。
    saved, widget = f"{key}_model_id", f"_{key}_select"
    if st.session_state.get(widget) not in choices:
        previous = st.session_state.get(saved)
        st.session_state[widget] = previous if previous in choices else choices[0]
    chosen = st.sidebar.selectbox("模型", choices, format_func=labels.__getitem__, key=widget)
    st.session_state[saved] = chosen
    return chosen
