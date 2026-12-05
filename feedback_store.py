# 本机反馈存储：每条评价写成一行 JSON，读取时只保留最近 20 条。
import json
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock

# 使用模块所在目录定位日志，不受启动 Streamlit 时的工作目录影响。
PATH = Path(__file__).resolve().parent / "data" / "feedback.jsonl"
# Streamlit 单进程内串行写入，避免同一时刻追加两行时交错。
_lock = Lock()


# 追加一条评价；如果上次写入没换行，先补一个换行再写。
def append_feedback(model, question, answer, rating):
    row = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "model": model,
           "question": question, "answer": answer, "score": rating["score"], "text": rating.get("text")}
    line = (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8")
    with _lock:
        PATH.parent.mkdir(parents=True, exist_ok=True)
        # 二进制追加便于检查最后一个字节；写入仍发生在文件尾部。
        with PATH.open("ab+") as log:
            if log.tell():
                log.seek(-1, 2)
                if log.read(1) != b"\n":
                    line = b"\n" + line
            log.write(line)


# 从末尾分块读取；长行先收集片段，完整组装后再解码 UTF-8。
def _reverse_lines(log, block_size=8192):
    position = log.seek(0, 2)
    # fragments 保存跨块长行的片段，暂不解码，避免拆断中文的 UTF-8 字节。
    fragments = []
    while position:
        size = min(block_size, position)
        position -= size
        log.seek(position)
        parts = log.read(size).split(b"\n")
        fragments.append(parts[-1])
        if len(parts) > 1:
            # 片段按从后往前的顺序读入，先反转拼好跨块行，再返回块内完整行。
            yield b"".join(reversed(fragments))
            yield from reversed(parts[1:-1])
            fragments = [parts[0]]  # 块首可能只是一行的后半部分，留给下一块拼接。
    if fragments:
        # 到达文件开头后，剩余片段就是最早的一行，无需再等前面的换行符。
        yield b"".join(reversed(fragments))


# 找到最近 20 条有效记录就停止读取；坏行直接跳过。
def recent():
    rows = []
    # 与追加共用锁，避免同进程写入时读到半条记录；读取不修改日志文件。
    with _lock:
        try:
            with PATH.open("rb") as log:
                for raw in _reverse_lines(log):
                    try:
                        row = json.loads(raw)
                    except ValueError:
                        continue
                    if isinstance(row, dict) and {"ts", "model", "question", "score"} <= row.keys():
                        rows.append(row)
                        if len(rows) == 20:
                            # 已按最新到最旧收集齐，无需扫描余下历史或反转结果。
                            break
        except FileNotFoundError:
            pass
    return rows
