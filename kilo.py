# Kilo HTTP 适配：不依赖 Streamlit，直接访问云端目录与聊天接口。
import asyncio
from contextlib import contextmanager
from time import monotonic, perf_counter, time

import httpx

BASE_URL = "https://ai-gateway.kilo.ai/api/v1"


class KiloError(RuntimeError):
    """可以直接显示的 Kilo 错误，不包含请求正文或凭据。"""


class RequestCancelled(Exception):
    """调用方停止等待；不把取消当成完整回答。"""


# 同步客户端用于目录查询，同时为每条聊天请求创建独立的异步客户端。
class KiloClient(httpx.Client):
    def __init__(self, *args, transport=None, **kwargs):
        super().__init__(*args, transport=transport, **kwargs)
        # 测试可注入同时支持同步/异步的 MockTransport，隔离真实网关。
        self.stream_transport = transport

    def async_client(self):
        # 每个请求独立持有异步连接池，不跨线程/事件循环共享异步资源。
        return httpx.AsyncClient(base_url=self.base_url, headers=self.headers,
                                 timeout=self.timeout, follow_redirects=False,
                                 transport=self.stream_transport)


# 目录客户端可在线程间复用；聊天结束只清理本次异步客户端，不关闭它。
def build_client(base_url, *, transport=None):
    return KiloClient(
        base_url=base_url.rstrip("/") + "/",
        headers={"user-agent": "streamlit-free-chat", "x-title": "streamlit-free-chat"},
        # 这里限制单次网络操作的等待时间；总时限由 stream_response 单独控制。
        timeout=httpx.Timeout(60.0, connect=10.0, pool=10.0),
        follow_redirects=False,
        transport=transport,
    )


# 优先识别 Kilo 业务错误码，再按 HTTP 状态码给出不包含上游原文的提示。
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


# 非成功响应先读完错误正文；即使不是 JSON，也能退回通用状态提示。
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
    # 用 ID 去重，后面按名称排序，减少上游目录顺序变化对选择器的影响。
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


# 在等待网络期间也检查截止时间和取消；取消任务会释放正在等待的连接。
async def _wait_network(awaitable, deadline, stop_event):
    task = asyncio.ensure_future(awaitable)
    try:
        while True:
            if stop_event is not None and stop_event.is_set():
                raise RequestCancelled()
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise KiloError("Kilo 请求已达到总时限，请缩短问题或稍后重试。")
            # 短暂等待同一个任务，不因轮询超时重发请求；醒来后继续检查取消。
            await asyncio.wait({task}, timeout=min(0.05, remaining))
            if task.done():
                return task.result()
    finally:
        # cancel 只发出取消信号，还要等待任务退出，才能完成连接清理。
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


class _SyncResponse:
    """只适配解析器需要的接口；所有网络读取仍是可取消的异步操作。"""

    def __init__(self, response, run):
        self.response, self.run = response, run
        self.status_code, self.headers = response.status_code, response.headers

    def read(self):
        return self.run(self.response.aread())

    def json(self):
        # check_status 已通过 read 读取正文，这里只解析内存中的内容。
        return self.response.json()

    def iter_bytes(self):
        # 每次异步取块都经过 run，等待下一块数据时同样受取消和总时限约束。
        chunks = self.response.aiter_bytes()
        while True:
            try:
                chunk = self.run(chunks.__anext__())
            except StopAsyncIteration:
                return
            yield chunk


# 保持同步调用界面，事件循环只在本次请求所属线程内运行。
@contextmanager
def stream_response(client, params, *, stop_event=None, total_timeout=120):
    # 整条请求共用同一个截止时间，收到新数据或心跳时不会重新计时。
    deadline = monotonic() + total_timeout
    loop = asyncio.new_event_loop()
    async_client, response = None, None

    def run(awaitable):
        return loop.run_until_complete(_wait_network(awaitable, deadline, stop_event))

    try:
        async_client = client.async_client()
        request = async_client.build_request(
            "POST", "chat/completions", json={**params, "stream": True},
            headers={"accept": "text/event-stream"},
        )
        response = run(async_client.send(request, stream=True))
        wrapped = _SyncResponse(response, run)
        check_status(wrapped)
        yield wrapped
    except httpx.TimeoutException as exc:
        raise KiloError("Kilo 请求超时，请缩短问题或稍后重试。") from exc
    except httpx.RequestError as exc:
        raise KiloError("Kilo 连接失败或读取中断，请检查网络后重试。") from exc
    finally:
        # 清理不再经过取消检查；即使请求已经取消，也必须尝试关闭各层资源。
        try:
            if response is not None:
                loop.run_until_complete(response.aclose())
        finally:
            try:
                if async_client is not None:
                    loop.run_until_complete(async_client.aclose())
                # SSE 可能在 [DONE] 时提前返回，收尾时一并关闭未耗尽的异步生成器。
                loop.run_until_complete(loop.shutdown_asyncgens())
            finally:
                loop.close()
