# 反馈页：给每条回答点赞/点踩，并把问答、模型和评分写入本地文件。
import streamlit as st
from streamlit_feedback import streamlit_feedback

import chat_ui
import feedback_store
import model_client

st.set_page_config(page_title="聊天反馈", page_icon="👍")
st.title("聊天反馈")
st.caption("提交评价后，问题、回答、模型和评价保存在本机 data/feedback.jsonl。")
# 反馈页有独立历史；round_id 在清空后递增，避免新对话复用旧评价控件。
history = st.session_state.setdefault("fb_messages", [])
round_id = st.session_state.setdefault("feedback_round", 0)
model = model_client.model_selector("feedback", force=st.sidebar.button("刷新模型"))
if st.sidebar.button("清空对话"):
    history.clear()
    round_id += 1
    st.session_state.feedback_round = round_id

# 只给助手回答显示评价控件；分页返回原始位置，key 不随翻页重新编号。
for i, message in chat_ui.history_window(history, "feedback"):
    with st.chat_message(message["role"]):
        st.markdown(message["content"])
        if message["role"] != "assistant":
            continue
        key = f"fb_{round_id}_{i}"
        # 已落盘的评价只展示状态，防止普通页面重跑再次追加同一条反馈。
        if message.get("feedback_saved"):
            st.caption(f"反馈已保存 {message.get('feedback_score', '')}".rstrip())
            continue
        retry_key = f"retry_{key}"
        # 有 pending_rating 说明之前保存失败，这次只等用户点重试。
        first_attempt = "pending_rating" not in message
        if first_attempt:
            rating = streamlit_feedback("thumbs", optional_text_label="补充说明（可选）", key=key)
            if rating is None:
                continue
            # 兼容组件返回字典或带属性的评分对象，统一保存为普通字典。
            score = rating.get("score") if isinstance(rating, dict) else getattr(rating, "score", None)
            text = rating.get("text") if isinstance(rating, dict) else getattr(rating, "text", None)
            if score is None:
                continue
            message["pending_rating"] = {"score": score, "text": text}
        # 只有首次提交或点击重试时才真正写文件。
        if first_attempt or st.session_state.get(retry_key, False):
            # 从原始历史取配对问题和回答时的模型，不依赖侧边栏当前选择。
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

# 新回答生成成功后重跑页面，让评价控件出现在最新回答下。
prompt = st.chat_input("输入问题", disabled=model is None or chat_ui.history_full(history))
if prompt and prompt.strip() and model and chat_ui.chat_turn(history, model, prompt):
    st.rerun()

# 可选的历史视图；读取失败只提示，不影响当前对话。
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
