"""超级管理员控制台：内联键盘交互面板。

所有群组配置操作均通过三层内联菜单完成，无需手打命令：

    /start（控制台首页）
      \u2514\u2500 \U0001f4cb 群组管理 \u2192 群组列表 \u2192 群组设置面板
      \u2514\u2500 \U0001f4ac 代理对话 \u2192 选择群组进入 FSM 代理问答

文本输入类操作使用 ``AdminPanelInputState`` FSM 管理：
进入输入状态前会清理残留状态；输入成功或发送 /cancel 后必定
``state.clear()``，避免状态泄漏污染后续交互。
"""

from aiogram import Router

admin_router = Router(name="admin_router")

# 按注册顺序导入子模块：
# 命令入口 → 面板导航 → 各配置域 → 文本输入型 FSM → 代理会话 → 私聊兜底（必须最后）
from src.bot.handlers.admin import (  # noqa: E402,F401,I001
    entry,
    panel,
    bots,
    proactive,
    flowctl,
    providers,
    provider_presets,
    llmconfig,
    tts_hub,
    tts_voices,
    tts_chat,
    tts_inputs,
    personas,
    prompt,
    timezone,
    global_config,
    retrieval_wizard,
    mcp_oauth,
    user_memory,
    reports,
    proxy,
)
