from aiogram.fsm.state import State, StatesGroup


class AdminProxyChatState(StatesGroup):
    """管理员私聊代理群组问答状态"""

    chatting = State()


class AdminPanelInputState(StatesGroup):
    """管理员面板文本输入状态（人设 / 自定义时区 / 高级配置项）

    进入任一状态时，state data 中携带：
    - ``panel_chat_id``: 正在配置的目标群组 ID
    - ``config_key``: 仅 waiting_config_value 使用，待输入的高级配置键名
    """

    waiting_prompt = State()
    waiting_tz_custom = State()
    waiting_config_value = State()


class AdminPersonaPresetState(StatesGroup):
    """管理员新增与编辑预设人设的 FSM 状态"""

    waiting_create_name = State()
    waiting_create_desc = State()
    waiting_create_prompt = State()
    waiting_edit_field = State()


class AdminTTSInputState(StatesGroup):
    """管理员 TTS 供应商、音色及双阈值配置的 FSM 文本输入状态"""

    waiting_input = State()


class AdminGlobalConfigInputState(StatesGroup):
    """管理员全局运行期配置项的 FSM 文本输入状态"""

    waiting_value = State()


class AdminRetrievalWizardState(StatesGroup):
    """管理员 Embedding / Rerank 厂商快速接入向导的 FSM 输入状态"""

    waiting_credentials = State()


class AdminUserMemoryInputState(StatesGroup):
    """管理员用户与群记忆配置的 FSM 文本输入状态"""

    waiting_max_items = State()
    waiting_daily_limit = State()
    waiting_group_memory_add = State()


class AdminReportInputState(StatesGroup):
    """管理员群聊定期报告配置的 FSM 文本输入状态"""

    waiting_min_messages = State()
