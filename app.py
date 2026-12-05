# 首页入口：检查配置、选择模型并完成多轮聊天。
import streamlit as st

import chat_ui
import model_client

st.set_page_config(page_title="Free Chat", page_icon="💬", layout="wide")
st.title("多模型聊天")
# 检查地址和 secrets；未填写可选配置时由共享层使用默认地址。
cfg = model_client.get_config()
if not cfg["ok"]:
    st.error(cfg["msg"])
    st.stop()

# 侧边栏：目录检查负责刷新缓存，模型选择器直接复用结果。
refresh = st.sidebar.button("刷新状态与模型")
state = model_client.list_models(force=refresh)  # 状态和选择器共用本次结果，包括失败结果。
if state["ok"]:
    label = "Kilo 目录可读取（缓存最多 5 分钟）"
    st.sidebar.caption(f"{label} · 上次检查 {state['ms']} ms · {cfg['base_url']}")
else:
    st.sidebar.warning(state["msg"])
model = model_client.model_selector("chat", result=state)
st.sidebar.caption("目录可读取不代表模型一定能回答；免费池内容可能被上游记录。")
temperature = st.sidebar.slider("temperature", 0.0, 1.0, 0.7, 0.05)
# 历史放在 session_state 中，页面重跑后仍然保留。
history = st.session_state.setdefault("messages", [])
if st.sidebar.button("清空对话"):
    history.clear()
# 分页只改变展示范围；完整历史仍保存在会话中，并可从侧边栏导出。
for _, message in chat_ui.history_window(history, "chat"):
    with st.chat_message(message["role"]):
        st.markdown(message["content"])
# 有可用模型且历史未满时才启用输入；共享聊天层还会检查本轮能否放入历史。
prompt = st.chat_input("输入问题", disabled=model is None or chat_ui.history_full(history))
if prompt and prompt.strip() and model:
    if chat_ui.chat_turn(history, model, prompt, temperature):
        # 成功后重跑，让分页和导出内容都包含刚保存的回答。
        st.rerun()
