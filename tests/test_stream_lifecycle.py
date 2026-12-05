# 请求生命周期测试：模拟网络等待和持续心跳，并用本机 HTTP 服务验证连接关闭。
import asyncio
from threading import Event, Timer
from time import monotonic

import httpx
import pytest

import kilo
import model_client


# 把总时限缩短到测试级别，确认各阶段都不会等到模拟的 5 秒阻塞结束。
@pytest.mark.parametrize("mode", ["headers", "sse", "json", "heartbeat"])
def test_deadline_covers_headers_body_and_heartbeats(mode):
    closed = []

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            if mode == "heartbeat":
                while True:
                    yield b": ping\n\n"
                    await asyncio.sleep(0.01)
            await asyncio.sleep(5)
            yield b""

        async def aclose(self):
            closed.append(True)

    async def respond(request):
        if mode == "headers":
            try:
                await asyncio.sleep(5)
            finally:
                closed.append(True)
        mime = "application/json" if mode == "json" else "text/event-stream"
        return httpx.Response(200, headers={"content-type": mime}, stream=Body())

    started = monotonic()
    with kilo.build_client("https://local.test/v1", transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(kilo.KiloError, match="总时限"):
            list(model_client.stream_chat("m", [], client=client, total_timeout=0.15))
        assert not client.is_closed
    assert monotonic() - started < 1.5
    assert closed


# 等实际进入阻塞后再取消，验证的是中断在途请求，而非请求开始前直接返回。
@pytest.mark.parametrize("mode", ["headers", "sse", "json"])
def test_cancel_interrupts_blocked_network_operation(mode):
    stop, entered, closed = Event(), Event(), []

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            entered.set()
            await asyncio.sleep(5)
            yield b""

        async def aclose(self):
            closed.append(True)

    async def respond(request):
        if mode == "headers":
            entered.set()
            try:
                await asyncio.sleep(5)
            finally:
                closed.append(True)
        mime = "application/json" if mode == "json" else "text/event-stream"
        return httpx.Response(200, headers={"content-type": mime}, stream=Body())

    def cancel():
        if entered.wait(1):
            stop.set()

    timer = Timer(0.05, cancel)
    timer.start()
    started = monotonic()
    try:
        with kilo.build_client("https://local.test/v1", transport=httpx.MockTransport(respond)) as client:
            assert list(model_client.stream_chat("m", [], client=client, stop_event=stop)) == []
            assert not client.is_closed
    finally:
        timer.join(2)
    assert monotonic() - started < 1.5
    assert entered.is_set() and closed


# 使用回环地址和系统分配的端口，不访问真实 Kilo；由服务端观察客户端断开。
def test_cancel_closes_real_socket(monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    entered, peer_closed, stop = Event(), Event(), Event()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            # 发出首段 SSE 后保持连接等待，让客户端在读取下一段时收到取消。
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            data = b'data: {"choices":[{"delta":{"content":"first"}}]}\n\n'
            self.wfile.write(f"{len(data):X}\r\n".encode() + data + b"\r\n")
            self.wfile.flush()
            entered.set()
            self.connection.settimeout(2)
            try:
                # EOF 或连接重置都说明客户端已关闭连接，不只是停止消费正文。
                if self.connection.recv(1) == b"":
                    peer_closed.set()
            except ConnectionResetError:
                peer_closed.set()
            self.close_connection = True

        def log_message(self, *args):
            pass

    # 本机验证绕过环境代理，避免外部网络配置干扰连接关闭的判断。
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=lambda: server.serve_forever(poll_interval=0.05), daemon=True)
    thread.start()

    def cancel():
        if entered.wait(2):
            stop.set()

    timer = Timer(0.1, cancel)
    timer.start()
    try:
        with kilo.build_client(f"http://127.0.0.1:{server.server_port}/v1") as client:
            list(model_client.stream_chat("m", [], client=client, stop_event=stop, total_timeout=2))
            assert not client.is_closed
        assert entered.is_set() and peer_closed.wait(1)
    finally:
        timer.join(3)
        server.shutdown()
        server.server_close()
        thread.join(1)
