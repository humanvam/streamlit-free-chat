import streamlit as st

import chat_ui
import ofm

st.set_page_config(page_title="Free Chat", page_icon="💬", layout="wide")
st.title("多模型聊天")
cfg = ofm.get_config()
if not cfg["ok"]:
    st.error(cfg["msg"])
    st.stop()

refresh = st.sidebar.button("刷新状态与模型")
state = ofm.health(force=refresh)
if state["ok"]:
    st.sidebar.caption(f"网关在线 · {state['ms']} ms · {cfg['base_url']}")
else:
    st.sidebar.warning(state["msg"])
model = ofm.model_selector("chat", force=refresh)
temperature = st.sidebar.slider("temperature", 0.0, 1.0, 0.7, 0.05)
history = st.session_state.setdefault("messages", [])
if st.sidebar.button("清空对话"):
    history.clear()
for message in history:
    with st.chat_message(message["role"]):
        st.markdown(message["content"])
prompt = st.chat_input("输入问题", disabled=model is None)
if prompt and prompt.strip() and model:
    chat_ui.chat_turn(history, model, prompt, temperature)
