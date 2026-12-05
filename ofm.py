# OFM 网关适配层：集中处理配置、模型清单、同步/流式聊天和界面提示。
import json
import os
import re
from codecs import getincrementaldecoder
from io import IncrementalNewlineDecoder
from itertools import chain
from time import perf_counter
from urllib.parse import urlsplit

import httpx
import streamlit as st
from openai import APIConnectionError, APITimeoutError, OpenAI

# 识别模型名中的 free 标记；分隔符不固定，所以用正则。
FREE_ID = re.compile(r"(?:^|[-/:_])free(?:$|[-/:_])", re.I)
# 从上游异常文字中提取 HTTP 4xx/5xx 状态码。
HTTP_CODE = re.compile(r"\b(?:error code|status(?: code)?|http)\s*[:=]?\s*([45]\d\d)\b", re.I)


class OFMError(RuntimeError):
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


# 合并 secrets 和环境变量，并检查地址、/v1 和示例 Key。
def get_config():
    invalid = {"ok": False, "base_url": None, "api_key": None}
    try:
        secrets = _read_secrets()
    except Exception:
        return {**invalid, "msg": "无法读取 Streamlit secrets，请检查 TOML 语法和文件权限。"}

    values = {}
    for name in ("OFM_BASE_URL", "OFM_API_KEY"):
        raw = secrets.get(name) or os.getenv(name, "")
        values[name] = raw.strip() if isinstance(raw, str) else ""
    missing = [name for name, value in values.items() if not value]
    if missing:
        return {**invalid, "msg": "缺少 OFM 配置：" + "、".join(missing)}

    base = values["OFM_BASE_URL"].rstrip("/")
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
        return {**invalid, "msg": "OFM_BASE_URL 需要含主机名和 /v1 的 HTTP(S) 地址。"}
    if values["OFM_API_KEY"] == "ofm-xxxxxxxx":
        return {**invalid, "msg": "请将示例 Key 换为本机 OFM 的 forwardKey。"}
    return {"ok": True, "base_url": base, "api_key": values["OFM_API_KEY"], "msg": ""}


# 客户端按地址和 Key 缓存，避免页面每次重跑都重新创建。
@st.cache_resource(show_spinner=False)
def _build_client(base_url, api_key):
    return OpenAI(base_url=base_url, api_key=api_key, timeout=60, max_retries=0)


# 页面只需要“有客户端就用”；缺少配置且 required=False 时返回 None。
def get_client(*, required=False):
    cfg = get_config()
    if cfg["ok"]:
        return _build_client(cfg["base_url"], cfg["api_key"])
    if required:
        raise OFMError(cfg["msg"])
    return None


# 沿异常链找最具体的原因，再翻译成用户能理解的提示。
def friendly_error(exc):
    chain = []
    current = exc
    while current is not None and all(current is not item for item in chain):
        chain.append(current)
        current = current.__cause__ or current.__context__
    for item in chain:
        if isinstance(item, OFMError):
            return str(item)
    codes = {400: "参数被模型拒绝", 401: "鉴权失败，请核对 forwardKey",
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
        message = codes.get(status, "上游服务暂不可用" if 500 <= status < 600 else "网关请求失败")
        return f"{message}（HTTP {status}）。"
    # 没有状态码时，再按异常类型区分超时、断流和连接失败。
    if any(isinstance(item, (TimeoutError, APITimeoutError, httpx.TimeoutException)) for item in chain):
        return "请求超时，请缩短上下文或稍后重试。"
    if any(isinstance(item, (httpx.RemoteProtocolError, httpx.ReadError)) for item in chain):
        return "读取网关响应时连接中断，请重试。"
    if any(isinstance(item, (ConnectionError, APIConnectionError, httpx.NetworkError)) for item in chain):
        return "连不上 OFM，请核对网关进程和端口。"
    return "模型调用失败，请查看本机 OFM 终端日志。"


# 健康检查缓存 15 秒；force 时只清当前地址。
@st.cache_data(ttl=15, show_spinner=False)
def _probe(base_url):
    started = perf_counter()
    response = httpx.get(base_url.removesuffix("/v1") + "/health", timeout=3)
    response.raise_for_status()
    # 必须确认返回 JSON 且确实是 OFM，避免把其他 200 服务当成在线。
    try:
        body = response.json()
    except ValueError:
        raise OFMError("/health 没有返回 JSON，请核对实际网关端口。") from None
    if not isinstance(body, dict) or body.get("ok") is not True:
        raise OFMError("网关健康检查未通过，请检查 /health 和端口。")
    if body.get("service") not in (None, "our-free-model", "our-free-model-standalone"):
        raise OFMError("该端口的 /health 来自其他服务，请核对 OFM 地址。")
    return round((perf_counter() - started) * 1000)


# 给页面用的健康状态：统一返回 ok、msg 和耗时。
def health(force=False):
    cfg = get_config()
    if not cfg["ok"]:
        return {"ok": False, "msg": cfg["msg"], "ms": None}
    try:
        if force:
            _probe.clear(cfg["base_url"])
        return {"ok": True, "msg": "", "ms": _probe(cfg["base_url"])}
    except Exception as exc:
        return {"ok": False, "msg": friendly_error(exc), "ms": None}


# 去重并优先排列免费模型；big-pickle、opencode/kilo 和名字带 free 的视为免费。
def classify_models(rows):
    models = {}
    for row in rows:
        mid = row.get("id")
        if not isinstance(mid, str) or not mid.strip():
            continue
        mid = mid.strip()
        owner = str(row.get("owned_by") or "").strip().casefold()
        free = mid.casefold() == "big-pickle" or owner in {"opencode", "kilo"} or bool(FREE_ID.search(mid))
        models.setdefault(mid, {"id": mid, "owned_by": owner, "free": free})
    return sorted(models.values(), key=lambda row: (not row["free"], row["id"].casefold()))


# 模型清单缓存 5 分钟；空清单按失败处理，避免缓存坏结果。
@st.cache_data(ttl=300, show_spinner=False)
def _catalog(base_url, api_key):
    page = _build_client(base_url, api_key).models.list()
    rows = classify_models(
        {"id": getattr(model, "id", None), "owned_by": getattr(model, "owned_by", "")}
        for model in page.data
    )
    if not rows:
        raise OFMError("模型清单为空，请检查网关渠道后刷新。")
    return rows


# 对外统一返回 {ok, rows, msg}，页面不用自己处理异常。
def list_models(force=False):
    cfg = get_config()
    if not cfg["ok"]:
        return {"ok": False, "rows": [], "msg": cfg["msg"]}
    try:
        if force:
            _catalog.clear(cfg["base_url"], cfg["api_key"])
        rows = _catalog(cfg["base_url"], cfg["api_key"])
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


# 组装 OpenAI 兼容请求；可选的 max_tokens 只在传入时发送。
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
        raise OFMError("回答达到输出上限，正文不完整，请缩短问题后重试。")
    if reason == "content_filter":
        raise OFMError("上游内容过滤中止了回答。")
    if reason in ("tool_calls", "function_call"):
        raise OFMError("模型请求调用工具，当前页面只支持文本回答。")
    raise OFMError("网关返回了未识别的结束原因，请查看 OFM 日志。")


# 非字符串正文（如图片或工具参数）当前页面不能展示。
def _text_content(value):
    if value is None:
        return ""
    if not isinstance(value, str):
        raise OFMError("模型返回了非文本正文，请换一个文本模型。")
    return value


# 非流式请求：一次拿到完整回答。
def chat_once(model, messages, temperature=0.7, max_tokens=None):
    response = get_client(required=True).chat.completions.create(**_request(model, messages, temperature, max_tokens))
    if not response.choices:
        return ""
    choice = response.choices[0]
    _check_finish(getattr(choice, "finish_reason", None))
    return _text_content(choice.message.content)


# 自己解析 SSE：SDK 的高层迭代不保证暴露结束原因。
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


# 流式请求：逐段返回文字，并确认收到正常结束标记。
def stream_chat(model, messages, temperature=0.7, max_tokens=None, *, client=None, stop_event=None):
    if stop_event is not None and stop_event.is_set():
        return
    if client is None:
        client = get_client(required=True)
    params = _request(model, messages, temperature, max_tokens)
    finished = False
    with client.chat.completions.with_streaming_response.create(**params, stream=True) as response:
        mime = response.headers.get("content-type", "").partition(";")[0].strip().lower()
        # 不是 SSE 时直接报错，避免把普通 JSON 当流解析。
        if mime != "text/event-stream":
            raise OFMError("网关没有返回 SSE 流，请核对模型和接口地址。")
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
                raise OFMError("网关流式数据格式异常，请重试。") from None
            if not isinstance(body, dict):
                raise OFMError("网关流式数据应为 JSON 对象。")
            if kind == "error" or "error" in body:
                detail = body.get("error", body)
                if isinstance(detail, dict):
                    status = detail.get("status_code") or detail.get("status") or detail.get("code")
                    detail = f"HTTP {status} {detail.get('message', '')}"
                raise OFMError(friendly_error(RuntimeError(str(detail))))
            # 没有 choices 的帧可能只带 usage，不影响正文。
            if not body.get("choices"):
                continue  # 例如只携带 usage 的帧
            choice = body["choices"][0]
            reason = choice.get("finish_reason")
            _check_finish(reason)
            finished = finished or reason == "stop"
            text = _text_content((choice.get("delta") or {}).get("content"))
            if text:
                yield text
    # 正常结束或用户取消；否则说明连接提前断了。
    if not finished and not (stop_event is not None and stop_event.is_set()):
        raise OFMError("流提前结束，收到的正文不完整，请重试。")


# 在侧边栏渲染搜索框和模型下拉框，并记住上次选择。
def model_selector(key, force=False):
    result = list_models(force=force)
    if not result["ok"]:
        st.sidebar.error(result["msg"])
        return None
    query = st.sidebar.text_input("搜索模型", key=f"_{key}_query").strip().casefold()
    labels = {row["id"]: f"[{'免费' if row['free'] else '可能需 Key'}] {row['id']}" for row in result["rows"]}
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
