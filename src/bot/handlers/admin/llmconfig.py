"""按群与全局默认 LLM 角色槽位绑定子菜单（点选模型与切换思考档位）。"""

import html

from aiogram import F
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery

from src.bot.filters.admin import SuperAdminFilter
from src.bot.handlers.admin import admin_router
from src.db.repositories import ChatRepository
from src.db.repositories import chat_repo as default_chat_repo
from src.db.repositories.llm import LLMRepository
from src.db.repositories.llm import llm_repo as default_llm_repo
from src.db.session import SessionFactory
from src.services.billing import GLOBAL_CONFIG_CHAT_ID

from .consts import LLM_SLOT_LABELS
from .llm_keyboards import (
    _build_chat_llm_binding_keyboard,
    _build_slot_model_picker_keyboard,
    _render_chat_llm_binding_text,
)
from .providers import _refresh_llmhub_panel
from .utils import _edit_panel, _get_chat_or_alert, _parse_cb_chat_id

_EFFORT_CYCLE = (None, "low", "medium", "high")


async def _refresh_chat_llm_panel(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    chat_id: int,
    c_repo: ChatRepository,
    l_repo: LLMRepository,
    prefix: str = "",
) -> bool:
    """刷新单群或全局的 LLM 绑定面板；群组不存在时已弹窗提示并返回 False。"""
    if chat_id == GLOBAL_CONFIG_CHAT_ID:
        await _refresh_llmhub_panel(callback, session_factory, l_repo, prefix=prefix)
        return True
    chat = await _get_chat_or_alert(callback, session_factory, chat_id, c_repo)
    if not chat:
        return False
    async with session_factory() as session:
        chat_cfg, global_cfg = await l_repo.get_chat_and_global_bindings(session, chat_id)
        text = _render_chat_llm_binding_text(
            chat.title or f"Chat {chat_id}", chat_id, chat_cfg, global_cfg
        )
    if prefix:
        text = f"{prefix}\n\n{text}"
    await _edit_panel(callback, text, _build_chat_llm_binding_keyboard(chat_id), is_html=True)
    return True


@admin_router.callback_query(F.data.startswith("adm:llmmenu:"), SuperAdminFilter())
async def cb_llm_menu(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
    llm_repository: LLMRepository = default_llm_repo,
) -> None:
    """进入单群 LLM 角色槽位配置菜单"""
    await state.clear()
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer("参数解析失败", show_alert=True)
        return
    if await _refresh_chat_llm_panel(callback, session_factory, chat_id, chat_repo, llm_repository):
        await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:llmslot:"), SuperAdminFilter())
async def cb_llm_slot_picker(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    llm_repository: LLMRepository = default_llm_repo,
) -> None:
    """打开某角色槽位 (main / scorer / vision) 的模型点选列表（支持分页）"""
    await state.clear()
    parts = callback.data.split(":", 4)
    chat_id = _parse_cb_chat_id(callback.data)
    slot = parts[3] if len(parts) > 3 else None
    try:
        page = max(0, int(parts[4])) if len(parts) > 4 else 0
    except ValueError:
        page = 0
    if chat_id is None or slot not in LLM_SLOT_LABELS:
        await callback.answer("参数解析失败", show_alert=True)
        return
    async with session_factory() as session:
        models = await llm_repository.list_models(session)
        binding = await llm_repository.get_binding(session, chat_id) if models else None
    if not models:
        await callback.answer(
            "尚未注册任何模型，请先在控制台【⚙️ 全局配置 -> 🌐 模型与供应商】中添加供应商与模型",
            show_alert=True,
        )
        return
    current_id = getattr(binding, f"{slot}_model_id", None) if binding else None
    scope_name = "全局默认" if chat_id == GLOBAL_CONFIG_CHAT_ID else f"群组 <code>{chat_id}</code>"
    label = LLM_SLOT_LABELS[slot]
    kb = _build_slot_model_picker_keyboard(chat_id, slot, models, current_id, page=page)
    await _edit_panel(
        callback,
        f"🎯 <b>选择{html.escape(label)}</b>（{scope_name}）\n\n请从下方已注册的模型中点选：",
        kb,
        is_html=True,
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:llmbind:"), SuperAdminFilter())
async def cb_llm_bind_model(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
    llm_repository: LLMRepository = default_llm_repo,
) -> None:
    """点选模型后绑定至对应角色槽位（model_id=0 表示清除并跟随默认）"""
    await state.clear()
    parts = callback.data.split(":", 4)
    if len(parts) < 5 or parts[3] not in LLM_SLOT_LABELS:
        await callback.answer("参数解析失败", show_alert=True)
        return
    try:
        chat_id = int(parts[2])
        model_id = int(parts[4])
    except ValueError:
        await callback.answer("参数解析失败", show_alert=True)
        return
    slot = parts[3]
    target_val = model_id if model_id > 0 else None
    async with session_factory.begin() as session:
        await llm_repository.upsert_binding(session, chat_id, **{f"{slot}_model_id": target_val})
    label = LLM_SLOT_LABELS[slot]
    msg = f"✅ {html.escape(label)}已更新。" if target_val else f"🧹 {html.escape(label)}已恢复默认。"
    if await _refresh_chat_llm_panel(
        callback, session_factory, chat_id, chat_repo, llm_repository, prefix=msg
    ):
        await callback.answer(msg)


def _resolve_effective_slot_model(chat_cfg, global_cfg, slot: str):
    """查找当前槽位实际生效的 LLMModel 对象"""
    attr = f"{slot}_model"
    m = (getattr(chat_cfg, attr, None) if chat_cfg else None) or (
        getattr(global_cfg, attr, None) if global_cfg else None
    )
    if m is None and slot == "scorer":
        m = (getattr(chat_cfg, "main_model", None) if chat_cfg else None) or (
            getattr(global_cfg, "main_model", None) if global_cfg else None
        )
    return m


@admin_router.callback_query(F.data.startswith("adm:llmeff:"), SuperAdminFilter())
async def cb_llm_cycle_effort(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
    llm_repository: LLMRepository = default_llm_repo,
) -> None:
    """一键循环切换主模型或打分模型的思考档位 (关闭 -> low -> medium -> high)"""
    parts = callback.data.split(":", 3)
    chat_id = _parse_cb_chat_id(callback.data)
    slot = parts[3] if len(parts) > 3 else None
    if chat_id is None or slot not in ("main", "scorer"):
        await callback.answer("参数解析失败", show_alert=True)
        return
    async with session_factory() as session:
        chat_cfg, global_cfg = await llm_repository.get_chat_and_global_bindings(session, chat_id)
    eff_model = _resolve_effective_slot_model(chat_cfg, global_cfg, slot)
    if eff_model is None or not eff_model.supports_reasoning:
        await callback.answer("当前生效模型未开启思考档位支持（可在模型详情中开启）", show_alert=True)
        return
    field_name = f"{slot}_reasoning_effort"
    cur = getattr(chat_cfg, field_name, None) if chat_cfg else None
    next_eff = _EFFORT_CYCLE[((_EFFORT_CYCLE.index(cur) if cur in _EFFORT_CYCLE else 0) + 1) % len(_EFFORT_CYCLE)]
    async with session_factory.begin() as session:
        await llm_repository.upsert_binding(session, chat_id, **{field_name: next_eff})
    disp = next_eff or "关闭"
    if await _refresh_chat_llm_panel(
        callback,
        session_factory,
        chat_id,
        chat_repo,
        llm_repository,
        prefix=f"🧠 思考档位已切换为 <code>{html.escape(disp)}</code>。",
    ):
        await callback.answer(f"思考档位：{disp}")


@admin_router.callback_query(F.data.startswith("adm:llmreset:"), SuperAdminFilter())
async def cb_llm_reset(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
    llm_repository: LLMRepository = default_llm_repo,
) -> None:
    """删除按群 LLM 配置，恢复全部跟随全局默认"""
    await state.clear()
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer("参数解析失败", show_alert=True)
        return
    async with session_factory.begin() as session:
        deleted = await llm_repository.delete_binding(session, chat_id)
    msg = "🧹 已恢复全局默认配置。" if deleted else "本来就是全局默认配置，无需恢复。"
    if await _refresh_chat_llm_panel(
        callback, session_factory, chat_id, chat_repo, llm_repository, prefix=msg
    ):
        await callback.answer()
