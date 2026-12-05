# 反馈存储测试：验证尾部读取量、跨块 Unicode 记录，以及坏行和空文件容错。
import json
from io import BytesIO

import pytest

import feedback_store


# 构造含必要字段的 UTF-8 日志行，让各用例只关注读取边界。
def record(question):
    return json.dumps({"ts": "now", "model": "m", "question": question, "score": "up"},
                      ensure_ascii=False).encode("utf-8")


# 同时检查返回内容与实际读取量，防止“只返回 20 条”却仍扫描整个文件。
def test_recent_reads_only_tail(monkeypatch):
    payload = b"\n".join(record(str(i)) for i in range(20_000)) + b"\n"

    # 分块读取和逐行遍历都计入字节数，能识别退回全量扫描的实现。
    class CountingFile(BytesIO):
        bytes_read = 0

        def read(self, size=-1):
            data = super().read(size)
            self.bytes_read += len(data)
            return data

        def __next__(self):
            data = super().__next__()
            self.bytes_read += len(data)
            return data

    log = CountingFile(payload)

    class Path:
        def open(self, mode):
            return log

    monkeypatch.setattr(feedback_store, "PATH", Path())
    assert [r["question"] for r in feedback_store.recent()] == [str(i) for i in range(19_999, 19_979, -1)]
    assert log.bytes_read < len(payload) // 10


# 让正文超过一个读取块，并覆盖无末尾换行、非法字节和超长损坏尾行。
@pytest.mark.parametrize("trailer", [b"", b"\n", b"\n\xff\nnull\n{}\n", b"\n" + b"x" * 20_000])
def test_recent_handles_long_unicode_records_and_broken_tail(monkeypatch, tmp_path, trailer):
    path = tmp_path / "feedback.jsonl"
    question = "中文资料🙂" * 5_000
    path.write_bytes(b"\n".join([record("old"), record(question), record("new")]) + trailer)
    monkeypatch.setattr(feedback_store, "PATH", path)
    assert [r["question"] for r in feedback_store.recent()] == ["new", question, "old"]


# 首次使用尚未生成日志，以及已创建但没有记录的日志，都应返回空列表。
def test_recent_missing_and_empty_file(monkeypatch, tmp_path):
    path = tmp_path / "feedback.jsonl"
    monkeypatch.setattr(feedback_store, "PATH", path)
    assert feedback_store.recent() == []
    path.touch()
    assert feedback_store.recent() == []
