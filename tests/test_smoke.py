# 冒烟脚本测试：只验证退出码，不访问真实网关。
import runpy
from pathlib import Path

import pytest

import ofm


# 只有忽略大小写和空白后等于 PONG，才返回 0。
@pytest.mark.parametrize(("reply", "exit_code"), [(" \npOnG\n", 0), ("NOT PONG", 1), ("", 1)])
def test_smoke_exit_code(monkeypatch, reply, exit_code):
    smoke = runpy.run_path(str(Path(__file__).with_name("smoke_ofm.py")))
    monkeypatch.setattr(ofm, "health", lambda **kw: {"ok": True})
    monkeypatch.setattr(ofm, "list_models", lambda **kw: {"ok": True, "rows": [{"id": "m", "free": True}]})
    monkeypatch.setattr(ofm, "chat_once", lambda *args: reply)
    assert smoke["main"]() == exit_code
