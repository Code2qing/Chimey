from aiogram.fsm.state import State, StatesGroup


class AdminProxyChatState(StatesGroup):
    """管理员私聊代理群组问答状态"""

    chatting = State()
