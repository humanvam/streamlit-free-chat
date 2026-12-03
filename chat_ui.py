from contextlib import closing
from time import monotonic

import streamlit as st

import ofm


def stream_answer(model, messages, temperature):
    slot = st.empty()
    slot.caption("等待模型返回首字…")
    pieces = []
    next_paint = 0.0
    try:
        with closing(ofm.stream_chat(model, messages, temperature)) as stream:
            for piece in stream:
                pieces.append(piece)
                now = monotonic()
                if now >= next_paint:
                    slot.markdown("".join(pieces) + "▌")
                    next_paint = now + 0.08
    except Exception as exc:
        slot.error(ofm.friendly_error(exc))
        return None
    answer = "".join(pieces)
    if not answer.strip():
        slot.warning("模型没有返回正文，请重试或换模型。")
        return None
    slot.markdown(answer)
    return answer


def chat_turn(history, model, prompt, temperature=0.7):
    user = {"role": "user", "content": prompt}
    with st.chat_message("user"):
        st.markdown(prompt)
    with st.chat_message("assistant"):
        answer = stream_answer(model, ofm.trim_messages([*history, user]), temperature)
    if answer is None:
        return False
    history.extend([user, {"role": "assistant", "content": answer, "model": model}])
    return True
