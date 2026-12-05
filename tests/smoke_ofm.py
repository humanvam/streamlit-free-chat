# 真实网关冒烟：最多试 10 个免费模型，至少一个回 PONG 才算通过。
import sys
from pathlib import Path
from time import perf_counter

# 允许直接运行脚本而不依赖安装项目包。
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ofm


# 检查顺序：存活 → 模型清单 → 免费模型 → 最小聊天请求。
def main():
    state = ofm.health(force=True)
    if not state["ok"]:
        print(state["msg"])
        return 1
    catalog = ofm.list_models(force=True)
    if not catalog["ok"]:
        print(catalog["msg"])
        return 1
    models = [r["id"] for r in catalog["rows"] if r["free"]]
    passed = 0
    print(f"免费候选 {len(models)} 个，检查前 {min(10, len(models))} 个。")
    for mid in models[:10]:
        start = perf_counter()
        try:
            reply = ofm.chat_once(mid, [{"role": "user", "content": "只回复 PONG"}])
        except Exception as exc:
            result = ofm.friendly_error(exc)
        else:
            # 只认精确的 PONG，忽略大小写和首尾空白。
            if reply.strip().casefold() == "pong":
                result = "OK"
                passed += 1
            else:
                result = "空正文" if not reply.strip() else "正文与 PONG 不符"
        print(f"{mid:<36} {perf_counter() - start:.2f} s  {result}")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
