# 冒烟脚本测试：只验证退出码，不访问真实网关。
import runpy
from pathlib import Path

import pytest

import model_client


# 只有忽略大小写和空白后等于 PONG，才返回 0。
@pytest.mark.parametrize(("reply", "exit_code"), [(" \npOnG\n", 0), ("NOT PONG", 1), ("", 1)])
def test_smoke_exit_code(monkeypatch, reply, exit_code):
    # 加载脚本但不触发 __main__，替换网关调用后再直接验证 main 的退出码。
    smoke = runpy.run_path(str(Path(__file__).with_name("smoke_kilo.py")))
    monkeypatch.delenv("SMOKE_MODEL", raising=False)
    monkeypatch.setattr(model_client, "list_models", lambda **kw: {"ok": True, "rows": [{"id": "m", "free": True}]})
    monkeypatch.setattr(model_client, "chat_once", lambda *args: reply)
    assert smoke["main"]() == exit_code
