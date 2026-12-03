import streamlit as st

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
    user = {"role": "user", "content": prompt}
    with st.chat_message("user"):
        st.markdown(prompt)
    with st.chat_message("assistant"):
        try:
            with st.spinner("生成中…"):
                answer = ofm.chat_once(model, ofm.trim_messages([*history, user]), temperature)
        except Exception as exc:
            st.error(ofm.friendly_error(exc))
        else:
            if answer.strip():
                st.markdown(answer)
                history.extend([user, {"role": "assistant", "content": answer, "model": model}])
            else:
                st.warning("模型没有返回正文，请重试或换模型。")
