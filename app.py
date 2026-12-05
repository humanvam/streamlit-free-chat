# 首页入口：检查配置、选择模型并完成多轮聊天。
import streamlit as st

import chat_ui
import ofm

st.set_page_config(page_title="Free Chat", page_icon="💬", layout="wide")
st.title("多模型聊天")
# 配置不完整时不继续请求网关。
cfg = ofm.get_config()
if not cfg["ok"]:
    st.error(cfg["msg"])
    st.stop()

# 侧边栏：刷新会同时清掉健康检查和模型清单的缓存。
refresh = st.sidebar.button("刷新状态与模型")
state = ofm.health(force=refresh)
if state["ok"]:
    st.sidebar.caption(f"网关在线 · {state['ms']} ms · {cfg['base_url']}")
else:
    st.sidebar.warning(state["msg"])
model = ofm.model_selector("chat", force=refresh)
temperature = st.sidebar.slider("temperature", 0.0, 1.0, 0.7, 0.05)
# 历史放在 session_state 中，页面重跑后仍然保留。
history = st.session_state.setdefault("messages", [])
if st.sidebar.button("清空对话"):
    history.clear()
for message in history:
    with st.chat_message(message["role"]):
        st.markdown(message["content"])
# 输入框只在有可用模型时启用；发送后交给共享聊天层处理。
prompt = st.chat_input("输入问题", disabled=model is None)
if prompt and prompt.strip() and model:
    chat_ui.chat_turn(history, model, prompt, temperature)
