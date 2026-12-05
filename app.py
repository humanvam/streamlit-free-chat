# 首页入口：检查配置、选择模型并完成多轮聊天。
import streamlit as st

import chat_ui
import model_client

st.set_page_config(page_title="Free Chat", page_icon="💬", layout="wide")
st.title("多模型聊天")
# 检查配置，配置不完整时不继续请求网关
cfg = model_client.get_config()
if not cfg["ok"]:
    st.error(cfg["msg"])
    st.stop()

# 侧边栏：目录检查负责刷新缓存，模型选择器直接复用结果。
refresh = st.sidebar.button("刷新状态与模型")
state = model_client.health(force=refresh)  # 点击刷新时重新读取 Kilo /models
if state["ok"]:
    label = "Kilo 目录可读取（缓存最多 5 分钟）"
    st.sidebar.caption(f"{label} · 上次检查 {state['ms']} ms · {cfg['base_url']}")
else:
    st.sidebar.warning(state["msg"])
model = model_client.model_selector("chat")  # 获取模型清单并选择模型
st.sidebar.caption("目录可读取不代表模型一定能回答；免费池内容可能被上游记录。")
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
