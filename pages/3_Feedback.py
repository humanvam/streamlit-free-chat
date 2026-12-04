import streamlit as st
from streamlit_feedback import streamlit_feedback

import chat_ui
import feedback_store
import ofm

st.set_page_config(page_title="聊天反馈", page_icon="👍")
st.title("聊天反馈")
st.caption("提交评价后，问题、回答、模型和评价保存在本机 data/feedback.jsonl。")
history = st.session_state.setdefault("fb_messages", [])
round_id = st.session_state.setdefault("feedback_round", 0)
model = ofm.model_selector("feedback", force=st.sidebar.button("刷新模型"))
if st.sidebar.button("清空对话"):
    history.clear()
    round_id += 1
    st.session_state.feedback_round = round_id

for i, message in enumerate(history):
    with st.chat_message(message["role"]):
        st.markdown(message["content"])
        if message["role"] != "assistant":
            continue
        key = f"fb_{round_id}_{i}"
        if message.get("feedback_saved"):
            st.caption(f"反馈已保存 {message.get('feedback_score', '')}".rstrip())
            continue
        retry_key = f"retry_{key}"
        first_attempt = "pending_rating" not in message
        if first_attempt:
            rating = streamlit_feedback("thumbs", optional_text_label="补充说明（可选）", key=key)
            if rating is None:
                continue
            score = rating.get("score") if isinstance(rating, dict) else getattr(rating, "score", None)
            text = rating.get("text") if isinstance(rating, dict) else getattr(rating, "text", None)
            if score is None:
                continue
            message["pending_rating"] = {"score": score, "text": text}
        if first_attempt or st.session_state.get(retry_key, False):
            question = history[i - 1]["content"] if i and history[i - 1]["role"] == "user" else ""
            try:
                feedback_store.append_feedback(message.get("model") or "未知", question, message["content"],
                                               message["pending_rating"])
            except OSError:
                pass  # 评价留在回答上，下面显示重试按钮。
            else:
                message["feedback_saved"] = True
                message["feedback_score"] = message.pop("pending_rating")["score"]
                st.caption(f"反馈已保存 {message['feedback_score']}")
                continue
        st.error("反馈尚未保存，请检查 data 目录的权限或磁盘空间。")
        st.button("重试保存", key=retry_key)

prompt = st.chat_input("输入问题", disabled=model is None)
if prompt and prompt.strip() and model and chat_ui.chat_turn(history, model, prompt):
    st.rerun()

if st.checkbox("查看最近 20 条反馈"):
    try:
        rows = feedback_store.recent()
    except OSError:
        st.warning("无法读取反馈文件，请检查 data 目录权限。")
    else:
        if not rows:
            st.info("还没有反馈记录。")
        for row in rows:
            st.text(f"{row['ts']} · {row['score']} · {row['model']} · {str(row['question'])[:60]}")
