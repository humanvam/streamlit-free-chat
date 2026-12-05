# 真实调用冒烟：只试一个免费模型，回 PONG 才算通过。
import os
import sys
from pathlib import Path
from time import perf_counter

# 允许直接运行脚本而不依赖安装项目包。
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import model_client


# 检查顺序：Kilo 免费清单 → 选一个模型 → 最小聊天请求。
def main():
    catalog = model_client.list_models(force=True)
    if not catalog["ok"]:
        print(catalog["msg"])
        return 1
    models = [r["id"] for r in catalog["rows"] if r["free"]]
    # 指定模型必须仍在当前免费目录中，避免失效配置落到付费或未知模型。
    selected = os.getenv("SMOKE_MODEL", "").strip()
    if not models or (selected and selected not in models):
        print("没有免费候选，或 SMOKE_MODEL 不在当前免费清单中。")
        return 1
    # 未指定时只测试首个候选，不遍历整个免费池，控制真实调用次数。
    model = selected or models[0]
    started = perf_counter()
    try:
        reply = model_client.chat_once(model, [{"role": "user", "content": "只回复 PONG"}])
    except Exception as exc:
        print(model_client.friendly_error(exc))
        return 1
    # 只认精确的 PONG，忽略大小写和首尾空白。
    ok = reply.strip().casefold() == "pong"
    result = "OK" if ok else "空正文" if not reply.strip() else "正文与 PONG 不符"
    print(f"{model} · {perf_counter() - started:.2f} s · {result}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
