# 环境自检脚本：检查依赖、Node/Bun、配置和 OFM 网关是否可用。
import shutil
import sys
from importlib.util import find_spec
from pathlib import Path

# 让脚本在项目根目录外运行时也能导入 ofm。
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


# 逐项检查，任何一项失败都返回非零退出码。
def main():
    print("Python", sys.version.split()[0], sys.executable)
    missing = [name for name in ("streamlit", "openai", "httpx", "streamlit_feedback", "pytest")
               if find_spec(name) is None]
    if missing:
        print("缺少依赖", ", ".join(missing))
        return 1
    import ofm

    print("Node", shutil.which("node") or "未在 PATH 中找到")
    print("Bun", shutil.which("bun") or "未在 PATH 中找到（OpenCode 车道需要）")
    # 先确认配置完整，再请求真实网关。
    cfg = ofm.get_config()
    if not cfg["ok"]:
        print(cfg["msg"])
        return 1
    state = ofm.health(force=True)
    if not state["ok"]:
        print(state["msg"])
        return 1
    print(f"网关存活 {cfg['base_url']} · {state['ms']} ms")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
