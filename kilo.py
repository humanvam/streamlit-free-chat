# Kilo HTTP 适配：不依赖 Streamlit，直接访问云端目录与聊天接口。
from contextlib import contextmanager
from time import perf_counter, time

import httpx

BASE_URL = "https://ai-gateway.kilo.ai/api/v1"


class KiloError(RuntimeError):
    """可以直接显示的 Kilo 错误，不包含请求正文或凭据。"""


# 客户端可在线程间复用；单次请求只关闭响应，不关闭共享客户端。
def build_client(base_url, *, transport=None):
    return httpx.Client(
        base_url=base_url.rstrip("/") + "/",
        headers={"user-agent": "streamlit-free-chat", "x-title": "streamlit-free-chat"},
        timeout=httpx.Timeout(60.0, connect=10.0, pool=10.0),
        follow_redirects=False,
        transport=transport,
    )


def error_message(status=None, payload=None):
    detail = payload.get("error", payload) if isinstance(payload, dict) else {}
    code = (detail.get("code") or detail.get("type")) if isinstance(detail, dict) else None
    if code == "PAID_MODEL_AUTH_REQUIRED":
        return "该模型要求 Kilo 账号，请刷新清单并选择免费模型。"
    messages = {
        400: "Kilo 拒绝了请求参数",
        401: "Kilo 拒绝了鉴权，匿名调用可能已不可用",
        403: "Kilo 拒绝了访问，可能涉及权限或地区限制",
        404: "Kilo 模型或接口不存在，请刷新清单",
        429: "Kilo 免费通道限流，请稍后重试或换模型",
    }
    if status in messages:
        return f"{messages[status]}（HTTP {status}）。"
    if isinstance(status, int) and status >= 500:
        return f"Kilo 上游服务暂不可用（HTTP {status}）。"
    return "Kilo 返回错误，请检查服务状态或换模型。"


def check_status(response):
    if response.status_code == 200:
        return
    response.read()
    try:
        payload = response.json()
    except ValueError:
        payload = None
    raise KiloError(error_message(response.status_code, payload))


# 只认目录的布尔免费标记，避免把名字含 free 的付费模型放进清单。
def fetch_models(client):
    started = perf_counter()
    try:
        response = client.get("models", headers={"accept": "application/json"}, timeout=15)
        check_status(response)
        try:
            body = response.json()
        except ValueError:
            raise KiloError("Kilo 模型目录没有返回 JSON。") from None
    except httpx.TimeoutException as exc:
        raise KiloError("读取 Kilo 模型目录超时，请稍后重试。") from exc
    except httpx.RequestError as exc:
        raise KiloError("连不上 Kilo，请检查网络或代理。") from exc
    if not isinstance(body, dict) or not isinstance(body.get("data"), list):
        raise KiloError("Kilo 模型目录格式异常：缺少 data 列表。")
    models = {}
    for row in body["data"]:
        if not isinstance(row, dict) or row.get("isFree") is not True:
            continue
        mid = row.get("id")
        if isinstance(mid, str) and mid.strip():
            mid = mid.strip()
            models.setdefault(mid, {"id": mid, "owned_by": "kilo", "free": True})
    if not models:
        raise KiloError("Kilo 当前没有明确标记为免费的模型。")
    return {
        "rows": sorted(models.values(), key=lambda row: row["id"].casefold()),
        "ms": round((perf_counter() - started) * 1000),
        "checked_at": time(),
    }


# 将响应交给共享解析层；异常、取消或生成器关闭时都会退出响应上下文。
@contextmanager
def stream_response(client, params):
    try:
        with client.stream(
            "POST", "chat/completions", json={**params, "stream": True},
            headers={"accept": "text/event-stream"},
        ) as response:
            check_status(response)
            yield response
    except httpx.TimeoutException as exc:
        raise KiloError("Kilo 请求超时，请缩短问题或稍后重试。") from exc
    except httpx.RequestError as exc:
        raise KiloError("Kilo 连接失败或读取中断，请检查网络后重试。") from exc
