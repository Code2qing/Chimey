"""超管私聊控制台：🎭 预设人设新增与编辑 FSM 文本输入处理器。"""

import html

from aiogram import F
from aiogram.fsm.context import FSMContext
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message
from sqlalchemy.exc import IntegrityError

from src.bot.filters.admin import SuperAdminFilter
from src.bot.handlers.admin import admin_router
from src.bot.states import AdminPersonaPresetState
from src.bot.utils.sender import safe_send_message
from src.db.repositories import PersonaPresetRepository
from src.db.repositories import persona_repo as default_persona_repo
from src.db.session import SessionFactory
from src.services.persona import (
    PERSONA_PROMPT_MAX_LEN,
    PersonaValidationError,
    validate_persona_description,
    validate_persona_name,
    validate_persona_prompt,
)

from .persona_keyboards import (
    _build_preset_detail_keyboard,
    _render_preset_detail_text,
)
from .utils import _send_panel_message

EDIT_FIELD_PROMPTS: dict[str, tuple[str, str]] = {
    "name": ("修改预设名称", "请输入新的预设人设名称（单行，不超过 64 字符）："),
    "description": (
        "修改对外简介",
        "请输入新的对外简介（展示给群组管理员，不超过 256 字符；发送 <code>-</code> 或点击下方按钮可清空）：",
    ),
    "prompt": (
        "修改人设提示词",
        f"请发送新的完整提示词正文（支持多行，不超过 {PERSONA_PROMPT_MAX_LEN} 字符）：",
    ),
}


async def load_preset_detail(
    session_factory: SessionFactory,
    repo: PersonaPresetRepository,
    preset_id: int,
):
    """短只读事务读取预设人设及其绑定群数。"""
    async with session_factory() as session:
        preset = await repo.get_preset(session, preset_id)
        if preset is None:
            return None, 0
        bound_count = await repo.count_bound_chats(session, preset_id)
    return preset, bound_count


async def _reply_preset_detail(
    message: Message,
    session_factory: SessionFactory,
    repo: PersonaPresetRepository,
    preset_id: int,
    banner_html: str,
) -> None:
    fresh, bound_count = await load_preset_detail(session_factory, repo, preset_id)
    if fresh is not None:
        await _send_panel_message(
            message.bot,
            message.chat.id,
            f"{banner_html}\n\n{_render_preset_detail_text(fresh, bound_count)}",
            _build_preset_detail_keyboard(fresh.id),
            is_html=True,
        )


def _validate_edit_payload(field: str, raw_text: str | None) -> dict[str, str | None]:
    validators = {
        "name": validate_persona_name,
        "description": validate_persona_description,
        "prompt": validate_persona_prompt,
    }
    fn = validators.get(field)
    if fn is None:
        raise PersonaValidationError("不支持的编辑字段。")
    return {field: fn(raw_text)}


@admin_router.message(
    AdminPersonaPresetState.waiting_create_name,
    SuperAdminFilter(),
    F.chat.type == "private",
    F.text,
)
async def handle_create_persona_name(
    message: Message,
    state: FSMContext,
    session_factory: SessionFactory,
    persona_repo: PersonaPresetRepository = default_persona_repo,
) -> None:
    """新增预设步骤 1/3：接收并校验预设名称。"""
    try:
        name = validate_persona_name(message.text)
    except PersonaValidationError as exc:
        await safe_send_message(
            message.bot, message.chat.id, f"⚠️ {exc} 请重新发送，或发送 /cancel 取消。",
            reply_to_message_id=message.message_id,
            parse_mode=None,
        )
        return
    async with session_factory() as session:
        existing = await persona_repo.get_preset_by_name(session, name)
    if existing is not None:
        await safe_send_message(
            message.bot, message.chat.id,
            f"⚠️ 已存在同名预设「{name}」，请换一个名称重新发送，或发送 /cancel 取消。",
            reply_to_message_id=message.message_id,
            parse_mode=None,
        )
        return
    await state.update_data(create_name=name)
    await state.set_state(AdminPersonaPresetState.waiting_create_desc)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="⏭️ 跳过简介", callback_data="adm:persona:skip_desc")],
            [InlineKeyboardButton(text="🔙 取消返回", callback_data="adm:personas:0")],
        ]
    )
    await _send_panel_message(
        message.bot,
        message.chat.id,
        f"➕ <b>新增预设人设（步骤 2/3）</b>\n\n"
        f"- 名称：<b>{html.escape(name)}</b>\n\n"
        "请发送该预设的<b>对外简介</b>（供群组管理员选择时参考，不会暴露底层提示词，不超过 256 字符）。\n"
        "也可点击「⏭️ 跳过简介」或发送 <code>-</code> 跳过。",
        kb,
        is_html=True,
    )


@admin_router.message(
    AdminPersonaPresetState.waiting_create_desc,
    SuperAdminFilter(),
    F.chat.type == "private",
    F.text,
)
async def handle_create_persona_desc(message: Message, state: FSMContext) -> None:
    """新增预设步骤 2/3：接收对外简介并进入提示词输入步骤。"""
    try:
        desc = validate_persona_description(message.text)
    except PersonaValidationError as exc:
        await safe_send_message(
            message.bot, message.chat.id, f"⚠️ {exc} 请重新发送，或发送 /cancel 取消。",
            reply_to_message_id=message.message_id,
            parse_mode=None,
        )
        return
    data = await state.get_data()
    safe_name = html.escape(str(data.get("create_name", "")))
    safe_desc = html.escape(desc) if desc else "（未设置）"
    await state.update_data(create_desc=desc)
    await state.set_state(AdminPersonaPresetState.waiting_create_prompt)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="🔙 取消返回", callback_data="adm:personas:0")]]
    )
    await _send_panel_message(
        message.bot,
        message.chat.id,
        f"➕ <b>新增预设人设（步骤 3/3）</b>\n\n"
        f"- 名称：<b>{safe_name}</b>\n"
        f"- 简介：{safe_desc}\n\n"
        f"请发送该预设的<b>完整人设提示词</b>（支持多行文本，不超过 {PERSONA_PROMPT_MAX_LEN} 字符）。\n"
        "发送 /cancel 可取消。",
        kb,
        is_html=True,
    )


@admin_router.message(
    AdminPersonaPresetState.waiting_create_prompt,
    SuperAdminFilter(),
    F.chat.type == "private",
    F.text,
)
async def handle_create_persona_prompt(
    message: Message,
    state: FSMContext,
    session_factory: SessionFactory,
    persona_repo: PersonaPresetRepository = default_persona_repo,
) -> None:
    """新增预设步骤 3/3：接收完整提示词并持久化入库。"""
    data = await state.get_data()
    name = data.get("create_name")
    desc = data.get("create_desc")
    if not name:
        await state.clear()
        await safe_send_message(
            message.bot, message.chat.id, "⚠️ 创建状态已失效，请重新操作。", parse_mode=None
        )
        return
    try:
        prompt = validate_persona_prompt(message.text)
    except PersonaValidationError as exc:
        await safe_send_message(
            message.bot, message.chat.id, f"⚠️ {exc} 请重新发送，或发送 /cancel 取消。",
            reply_to_message_id=message.message_id,
            parse_mode=None,
        )
        return
    try:
        async with session_factory.begin() as session:
            preset = await persona_repo.create_preset(
                session, name=name, prompt=prompt, description=desc
            )
            preset_id = preset.id
    except IntegrityError:
        await state.clear()
        await safe_send_message(
            message.bot, message.chat.id,
            f"❌ 预设「{name}」已存在（可能刚刚被其他管理员创建），请刷新预设列表查看。",
            parse_mode=None,
        )
        return
    await state.clear()
    await _reply_preset_detail(
        message,
        session_factory,
        persona_repo,
        preset_id,
        f"✅ 预设人设「<b>{html.escape(name)}</b>」已创建！",
    )


async def _check_duplicate_edit_name(
    message: Message,
    session_factory: SessionFactory,
    persona_repo: PersonaPresetRepository,
    preset_id: int,
    new_name: str,
) -> bool:
    """检查修改后的预设名称是否与其他预设重名；重名时回复提示并返回 True。"""
    async with session_factory() as session:
        dup = await persona_repo.get_preset_by_name(session, new_name)
    if dup is not None and dup.id != preset_id:
        await safe_send_message(
            message.bot, message.chat.id,
            f"⚠️ 已存在同名预设「{new_name}」，请换一个名称重试。",
            reply_to_message_id=message.message_id,
            parse_mode=None,
        )
        return True
    return False


@admin_router.message(
    AdminPersonaPresetState.waiting_edit_field,
    SuperAdminFilter(),
    F.chat.type == "private",
    F.text,
)
async def handle_edit_persona_field(
    message: Message,
    state: FSMContext,
    session_factory: SessionFactory,
    persona_repo: PersonaPresetRepository = default_persona_repo,
) -> None:
    """处理预设名称 / 简介 / 提示词的单字段更新输入。"""
    data = await state.get_data()
    preset_id, field = data.get("preset_id"), data.get("edit_field")
    if not preset_id or field not in EDIT_FIELD_PROMPTS:
        await state.clear()
        await safe_send_message(
            message.bot, message.chat.id, "⚠️ 编辑状态已失效，请重新操作。", parse_mode=None
        )
        return
    try:
        updates = _validate_edit_payload(field, message.text)
    except PersonaValidationError as exc:
        await safe_send_message(
            message.bot, message.chat.id, f"⚠️ {exc} 请重新发送，或发送 /cancel 取消。",
            reply_to_message_id=message.message_id,
            parse_mode=None,
        )
        return
    if field == "name" and await _check_duplicate_edit_name(
        message, session_factory, persona_repo, preset_id, updates["name"] or ""
    ):
        return
    try:
        async with session_factory.begin() as session:
            updated = await persona_repo.update_preset(session, preset_id, **updates)
    except IntegrityError:
        await safe_send_message(
            message.bot, message.chat.id, "⚠️ 该名称已被占用，请换一个名称重试。",
            reply_to_message_id=message.message_id,
            parse_mode=None,
        )
        return
    await state.clear()
    if updated is None:
        await safe_send_message(
            message.bot, message.chat.id, "⚠️ 目标预设已不存在。", parse_mode=None
        )
        return
    await _reply_preset_detail(
        message, session_factory, persona_repo, preset_id, "✅ 预设人设已更新！"
    )
