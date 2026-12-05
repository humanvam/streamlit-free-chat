# 多模型对比页：同一问题并发请求，各列独立显示文字、错误和耗时。
import queue
import threading
from contextlib import closing
from time import monotonic

import streamlit as st

import model_client

st.set_page_config(page_title="模型对比", page_icon="⚖️", layout="wide")
st.title("多模型对比")


# 每个模型一个线程；主线程只从队列取事件，避免并发更新界面。
def compare(models, question, client, *, total_timeout=120):
    # 事件统一携带模型、类型、内容和耗时；stop 同时通知所有工作线程收尾。
    events = queue.Queue()
    stop = threading.Event()

    def worker(mid):
        start = monotonic()
        try:
            # 客户端由主线程提前取得，工作线程不访问 Streamlit 配置或会话状态。
            stream = model_client.stream_chat(mid, [{"role": "user", "content": question}],
                                     client=client, stop_event=stop)
            with closing(stream):
                for piece in stream:
                    if stop.is_set():
                        return
                    # 每段文字都带上从开始到现在的耗时。
                    events.put((mid, "text", piece, monotonic() - start))
            events.put((mid, "done", "", monotonic() - start))
        except Exception as exc:
            # 一个模型失败不能影响其他列。
            events.put((mid, "error", model_client.friendly_error(exc), monotonic() - start))

    # 每个模型保留结果、占位区域和已收到的文字片段。
    results, slots, buffers = {}, {}, {}
    next_paint = dict.fromkeys(models, 0.0)
    for col, mid in zip(st.columns(len(models)), models):
        col.caption(mid)
        slots[mid] = col.empty()
        slots[mid].caption("等待首字…")
        buffers[mid] = []
        results[mid] = {"first": None, "total": None, "error": ""}

    # pending 记录还没结束的模型；整体等待时限由参数控制，默认 120 秒。
    pending = set(models)
    deadline = monotonic() + total_timeout
    workers = []
    try:
        for mid in models:
            thread = threading.Thread(target=worker, args=(mid,), daemon=True)
            thread.start()
            workers.append(thread)
        # 主线程持续消费队列，直到所有模型结束或到达截止时间。
        while pending:
            remaining = deadline - monotonic()
            if remaining <= 0:
                break
            try:
                # 队列暂时没有事件也定期醒来，避免错过整体截止时间。
                mid, kind, value, elapsed = events.get(timeout=min(0.2, remaining))
            except queue.Empty:
                continue
            row = results[mid]
            if kind == "text":
                if row["first"] is None:
                    row["first"] = elapsed
                buffers[mid].append(value)
                now = monotonic()
                if now >= next_paint[mid]:
                    slots[mid].markdown("".join(buffers[mid]) + "▌")
                    next_paint[mid] = now + 0.08
            else:
                pending.remove(mid)
                row["total"] = elapsed
                row["error"] = value
                if kind == "error":
                    slots[mid].error(value)
                elif buffers[mid]:
                    slots[mid].markdown("".join(buffers[mid]))
    finally:
        # 正常结束、页面中途退出或出现异常，都要通知未完成的请求取消。
        stop.set()
        # 网络读取每 50 ms 检查取消；给所有工作线程合计 1 秒清理连接。
        cleanup_deadline = monotonic() + 1
        for thread in workers:
            thread.join(timeout=max(0, cleanup_deadline - monotonic()))
    # 收尾：超时和空正文都转成可显示的错误说明。
    for mid, row in results.items():
        row["text"] = "".join(buffers[mid])
        if mid in pending:
            row["error"] = f"已达到 {total_timeout:g} 秒，页面停止等待。"
        elif not row["error"] and not row["text"].strip():
            row["error"] = "模型没有返回正文。"
    return results


# 模型清单决定可选项；至少两个模型才能对比。
catalog = model_client.list_models(force=st.sidebar.button("刷新模型"))
if not catalog["ok"]:
    st.error(catalog["msg"])
rows = catalog["rows"]
labels = {r["id"]: f"[{'免费' if r['free'] else '可能需 Key'}] {r['id']}" for r in rows}
with st.form("compare"):
    models = st.multiselect("选择 2–4 个模型", list(labels), default=[r["id"] for r in rows if r["free"]][:3],
                            max_selections=4, format_func=labels.__getitem__)
    question = st.text_area("同一个问题", "用三句话解释什么是 RAG").strip()
    run = st.form_submit_button("开始对比", disabled=len(rows) < 2)
if len(rows) < 2 and catalog["ok"]:
    st.info("清单至少需要两个模型才能进行对比。")
# 提交后先取客户端，再交给 compare 创建线程。
if run:
    if len(models) < 2 or not question:
        st.warning("请选择至少两个模型并输入问题。")
    else:
        try:
            client = model_client.get_client(required=True)
        except Exception as exc:
            st.error(model_client.friendly_error(exc))
        else:
            # 实时区域只在生成期间存在，结束后用保存的结果统一重绘，避免重复显示。
            live = st.empty()
            with live.container():
                results = compare(models, question, client)
            live.empty()
            st.session_state.comparison = (question, results)

# 页面重跑后从 session_state 恢复上次对比结果。
if saved := st.session_state.get("comparison"):
    last_question, results = saved
    st.caption(f"上次对比 · {last_question}")
    for col, (mid, row) in zip(st.columns(len(results)), results.items()):
        col.caption(mid)
        if row["text"].strip():
            if row["error"]:
                col.caption("已收到的部分正文")
            col.markdown(row["text"])
        if row["error"]:
            col.warning(row["error"])
        first = "—" if row["first"] is None else f"{row['first']:.2f} s"
        total = "—" if row["total"] is None else f"{row['total']:.2f} s"
        col.caption(f"首字 {first} · 总耗时 {total}")
