# 环境自检脚本：检查 Python 依赖、Kilo 地址和云端目录。
import sys
from importlib.util import find_spec
from pathlib import Path

# 让脚本在项目根目录外运行时也能导入 model_client。
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


# 逐项检查，任何一项失败都返回非零退出码。
def main():
    print("Python", sys.version.split()[0], sys.executable)
    # 先检查运行依赖再导入共享层，缺包时给出清单；启动应用不要求安装 pytest。
    missing = [name for name in ("streamlit", "httpx", "streamlit_feedback")
               if find_spec(name) is None]
    if missing:
        print("缺少依赖", ", ".join(missing))
        return 1
    import model_client

    # 先确认地址合法，再请求 Kilo 目录。
    cfg = model_client.get_config()
    if not cfg["ok"]:
        print(cfg["msg"])
        return 1
    # 自检强制刷新，避免把之前缓存的成功目录当成本次网络检查结果。
    state = model_client.health(force=True)
    if not state["ok"]:
        print(state["msg"])
        return 1
    print(f"接口检查通过 {cfg['base_url']} · {state['ms']} ms")
    print("这只验证目录，不代表模型推理通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
