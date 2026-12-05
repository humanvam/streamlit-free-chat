# 聊天界面复用层：负责流式显示、历史容量、分页导出，以及完整回答的保存。
import json
from contextlib import closing
from time import monotonic

import streamlit as st

import model_client

# 页面保留量与发给模型的上下文预算分开计算，避免长会话无限占用内存。
MAX_HISTORY_TURNS = 100
MAX_HISTORY_CHARS = 240_000
PAGE_TURNS = 20


# 按用户消息计算轮数；任一容量达到上限后，由页面提示导出并清空。
def history_full(history):
    return (sum(m["role"] == "user" for m in history) >= MAX_HISTORY_TURNS
            or sum(len(m["content"]) for m in history) >= MAX_HISTORY_CHARS)


def history_window(history, key):
    """只渲染一页；返回原始索引，保持评价控件与原消息的对应关系。"""
    page_key, size_key = f"{key}_history_page", f"{key}_history_size"
    # 只在新增或清空消息时回到最新页，普通控件重跑保留当前页码。
    if st.session_state.get(size_key) != len(history):
        st.session_state[page_key] = 1
        st.session_state[size_key] = len(history)
    if not history:
        return []
    # 导出包含全部历史，不受当前页码影响，也不自动写入服务器磁盘。
    st.sidebar.download_button("导出完整对话", json.dumps(history, ensure_ascii=False, indent=2),
                               file_name=f"{key}-history.json", mime="application/json", key=f"{key}_export")
    if history_full(history):
        st.warning("对话历史已达到容量上限，请先导出完整对话，再清空后继续。")
    # chat_turn 成对保存 user/assistant，因此每轮对应两条消息。
    page_size = PAGE_TURNS * 2
    pages = (len(history) + page_size - 1) // page_size
    page = 1
    if pages > 1:
        if not 1 <= st.session_state.get(page_key, 1) <= pages:
            st.session_state[page_key] = 1
        page = st.sidebar.number_input("历史页（1 为最新）", min_value=1, max_value=pages,
                                       step=1, key=page_key)
        st.sidebar.caption(f"每页最多 {PAGE_TURNS} 轮，共 {pages} 页。")
    end = len(history) - (page - 1) * page_size
    start = max(0, end - page_size)
    # 原始索引用于反馈控件的 key，翻页后仍指向同一条回答。
    return enumerate(history[start:end], start)


# 边接收边显示；出错或空正文返回 None，调用方据此决定是否保存。
def stream_answer(model, messages, temperature):
    slot = st.empty()
    slot.caption("等待模型返回首字…")
    pieces = []
    next_paint = 0.0
    try:
        # 页面渲染中途退出时也关闭生成器，让传输层释放本次请求资源。
        with closing(model_client.stream_chat(model, messages, temperature)) as stream:
            for piece in stream:
                pieces.append(piece)
                # 限制刷新频率，避免每个小片段都重绘页面。
                now = monotonic()
                if now >= next_paint:
                    slot.markdown("".join(pieces) + "▌")
                    next_paint = now + 0.08
    except Exception as exc:
        slot.error(model_client.friendly_error(exc))
        return None
    answer = "".join(pieces)
    if not answer.strip():
        slot.warning("模型没有返回正文，请重试或换模型。")
        return None
    # 最后一段可能被刷新节流跳过，结束时补一次完整正文并移除光标。
    slot.markdown(answer)
    return answer


# 完成一轮对话：回答成功且容量允许时，才把用户和助手消息一起写进历史。
def chat_turn(history, model, prompt, temperature=0.7):
    # 请求前先检查已知的历史与问题长度，不为放不下的问题调用模型。
    used = sum(len(m["content"]) for m in history)
    if history_full(history) or used + len(prompt) >= MAX_HISTORY_CHARS:
        st.warning("对话历史容量不足，请先导出完整对话，再清空后继续。")
        return False
    user = {"role": "user", "content": prompt}
    with st.chat_message("user"):
        st.markdown(prompt)
    with st.chat_message("assistant"):
        answer = stream_answer(model, [*history, user], temperature)
    if answer is None:
        return False
    # 回答长度只能在生成后确定；放不下时保留显示并提示复制，不删除旧记录。
    if used + len(prompt) + len(answer) > MAX_HISTORY_CHARS:
        st.warning("本次回答已展示，但因容量不足未写入历史。请复制本次回答，并导出旧对话后清空。")
        return False
    # 保存回答时的模型，避免用户切换模型后把反馈记到新模型名下。
    history.extend([user, {"role": "assistant", "content": answer, "model": model}])
    return True
