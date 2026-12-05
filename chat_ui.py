# 聊天界面复用层：负责流式显示，以及“回答完整后才写入历史”。
from contextlib import closing
from time import monotonic

import streamlit as st

import model_client


# 边接收边显示；出错或空正文返回 None，调用方据此决定是否保存。
def stream_answer(model, messages, temperature):
    slot = st.empty()
    slot.caption("等待模型返回首字…")
    pieces = []
    next_paint = 0.0
    try:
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
    slot.markdown(answer)
    return answer


# 完成一轮对话：成功才把用户和助手消息一起写进历史。
def chat_turn(history, model, prompt, temperature=0.7):
    user = {"role": "user", "content": prompt}
    with st.chat_message("user"):
        st.markdown(prompt)
    with st.chat_message("assistant"):
        answer = stream_answer(model, model_client.trim_messages([*history, user]), temperature)
    if answer is None:
        return False
    history.extend([user, {"role": "assistant", "content": answer, "model": model}])
    return True
