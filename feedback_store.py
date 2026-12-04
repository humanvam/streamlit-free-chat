import json
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock

PATH = Path(__file__).resolve().parent / "data" / "feedback.jsonl"
_lock = Lock()


def append_feedback(model, question, answer, rating):
    row = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "model": model,
           "question": question, "answer": answer, "score": rating["score"], "text": rating.get("text")}
    line = (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8")
    with _lock:
        PATH.parent.mkdir(parents=True, exist_ok=True)
        with PATH.open("ab+") as log:
            if log.tell():
                log.seek(-1, 2)
                if log.read(1) != b"\n":
                    line = b"\n" + line
            log.write(line)


def recent():
    rows = deque(maxlen=20)
    with _lock:
        try:
            with PATH.open("rb") as log:
                for raw in log:
                    try:
                        row = json.loads(raw)
                    except ValueError:
                        continue
                    if isinstance(row, dict) and {"ts", "model", "question", "score"} <= row.keys():
                        rows.append(row)
        except FileNotFoundError:
            pass
    return list(reversed(rows))
