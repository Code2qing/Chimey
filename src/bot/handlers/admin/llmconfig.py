"""按群独立 LLM 配置：超管专属子菜单。

交互为草稿模式：逐项填写进 FSM 草稿，点「💾 保存配置」时统一做
完整性校验（1B 整套必填）+ 真实连通性测试，通过后才 upsert 入库。
"""

import logging

from aiogram import F
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from sqlalchemy.ext.asyncio import AsyncSession

from src.bot.filters.admin import SuperAdminFilter
from src.bot.handlers.admin import admin_router
from src.bot.states import AdminPanelInputState
from src.bot.utils.sender import markdown_to_telegram_html, safe_send_message
from src.db.repositories import ChatRepository
from src.db.repositories import chat_repo as default_chat_repo
from src.services.llm_config import (
    LLMConfigError,
    LLMConfigValidationError,
    decrypt_api_key,
    encrypt_api_key,
    is_scorer_customized,
    mask_api_key,
    test_llm_triple,
    validate_llm_config_fields,
)

from .consts import LLM_CONFIG_FIELDS
from .keyboards import _build_llmmenu_keyboard, _render_llm_text
from .utils import _edit_panel, _get_chat_or_alert, _parse_cb_chat_id

logger = logging.getLogger("memoflow.admin.llmconfig")

_KEY_FIELDS = ("api_key", "vision_api_key", "scorer_api_key")
# _KEPT 哨兵：合并时表示沿用已保存的 key（明文不可见，仅做非空占位）
_KEPT = "（已保存）"


def _parse_llm_field_value(key: str, text: str) -> tuple[bool, str | None]:
    """解析单个字段输入。返回 (ok, value)，value=None 表示清除该字段。"""
    t = (text or "").strip()
    if t in ("-", "－", "无", "清除", "clear"):
        if key in ("model", "api_key", "api_base"):
            return False, "该字段必填，不能清除"
        return True, None
    if key in ("api_base", "vision_api_base", "scorer_api_base"):
        if not t:
            if key in ("vision_api_base", "scorer_api_base"):
                return True, None
            return False, "不能为空"
        if not t.startswith(("http://", "https://")):
            return False, "必须以 http:// 或 https:// 开头"
        return True, t
    if key in ("reasoning_effort", "scorer_reasoning_effort"):
        low = t.lower()
        if low not in ("low", "medium", "high"):
            return False, "只能是 low / medium / high，发送 - 则关闭"
        return True, low
    if key == "vision_mode":
        low = t.lower()
        if low not in ("auto", "direct", "adapter"):
            return False, "只能是 auto / direct / adapter，发送 - 则恢复 auto"
        return True, low
    if key == "vision_timeout":
        try:
            v = float(t)
        except ValueError:
            return False, "请输入数字"
        if v <= 0:
            return False, "必须是正数"
        return True, str(v)
    if not t:
        return False, "不能为空"
    return True, t


def _merge_config(row, draft: dict) -> dict:
    """合并已保存行与草稿：草稿优先（含显式清除 None），key 字段用哨兵占位。"""

    def pick(field: str, row_val):
        return draft[field] if field in draft else row_val

    return {
        "model": pick("model", row.model if row else None),
        "api_key": pick("api_key", _KEPT if row and row.api_key_enc else None),
        "api_base": pick("api_base", row.api_base if row else None),
        "reasoning_effort": pick(
            "reasoning_effort", row.reasoning_effort if row else None
        ),
        "vision_mode": pick("vision_mode", row.vision_mode if row else None),
        "vision_model": pick("vision_model", row.vision_model if row else None),
        "vision_api_key": pick(
            "vision_api_key", _KEPT if row and row.vision_api_key_enc else None
        ),
        "vision_api_base": pick(
            "vision_api_base", row.vision_api_base if row else None
        ),
        "vision_timeout": pick(
            "vision_timeout",
            str(row.vision_timeout) if row and row.vision_timeout else None,
        ),
        "scorer_model": pick("scorer_model", row.scorer_model if row else None),
        "scorer_api_key": pick(
            "scorer_api_key", _KEPT if row and row.scorer_api_key_enc else None
        ),
        "scorer_api_base": pick(
            "scorer_api_base", row.scorer_api_base if row else None
        ),
        "scorer_reasoning_effort": pick(
            "scorer_reasoning_effort", row.scorer_reasoning_effort if row else None
        ),
    }


def _vision_customized(merged: dict) -> bool:
    vm = (merged.get("vision_model") or "").strip()
    vk = (merged.get("vision_api_key") or "").strip()
    return bool(vm or (vk and vk != _KEPT))


async def _render_llm_menu(
    state: FSMContext,
    session: AsyncSession,
    chat_id: int,
    repo: ChatRepository,
) -> tuple[str, InlineKeyboardMarkup]:
    """组装 LLM 菜单文本与键盘。解密失败时返回错误文本 + 仅返回按钮。"""
    data = await state.get_data()
    draft = dict(data.get("llm_draft") or {})
    row = await repo.get_llm_config(session, chat_id)
    saved = None
    if row is not None:
        try:
            key_mask = mask_api_key(decrypt_api_key(row.api_key_enc))
            v_key_mask = (
                mask_api_key(decrypt_api_key(row.vision_api_key_enc))
                if row.vision_api_key_enc
                else None
            )
            s_key_mask = (
                mask_api_key(decrypt_api_key(row.scorer_api_key_enc))
                if row.scorer_api_key_enc
                else None
            )
        except LLMConfigError as exc:
            back = InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text="🔙 返回设置",
                            callback_data=f"adm:menu:{chat_id}",
                        )
                    ]
                ]
            )
            return f"⚠️ {exc}", back
        vision_summary = None
        if row.vision_model:
            vision_summary = (
                f"`{row.vision_mode or 'auto'}` · `{row.vision_model}`"
                + (f" · key `{v_key_mask}`" if v_key_mask else "")
            )
        scorer_summary = None
        if row.scorer_model:
            scorer_summary = f"`{row.scorer_model}`" + (
                f" · key `{s_key_mask}`" if s_key_mask else ""
            )
        saved = {
            "model": row.model,
            "api_key_mask": key_mask,
            "api_base": row.api_base,
            "reasoning_effort": row.reasoning_effort,
            "vision_summary": vision_summary,
            "scorer_summary": scorer_summary,
        }
    return _render_llm_text(saved, draft), _build_llmmenu_keyboard(chat_id, draft)


@admin_router.callback_query(F.data.startswith("adm:llmmenu:"), SuperAdminFilter())
async def cb_llm_menu(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    chat_repo: ChatRepository | None = None,
) -> None:
    """进入按群 LLM 配置菜单；清理残留输入状态，但保留未保存的草稿"""
    data = await state.get_data()
    draft = data.get("llm_draft")
    await state.clear()
    if draft:
        await state.update_data(llm_draft=draft)
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer("参数解析失败", show_alert=True)
        return
    repo = chat_repo or default_chat_repo
    chat = await _get_chat_or_alert(callback, session, chat_id, repo)
    if not chat:
        return
    text, kb = await _render_llm_menu(state, session, chat_id, repo)
    await _edit_panel(callback, text, kb)
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:llm:"), SuperAdminFilter())
async def cb_llm_input(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    chat_repo: ChatRepository | None = None,
) -> None:
    """进入某 LLM 配置项的文本输入状态"""
    parts = callback.data.split(":", 3)
    chat_id = _parse_cb_chat_id(callback.data)
    key = parts[3] if len(parts) > 3 else None
    if chat_id is None or key not in LLM_CONFIG_FIELDS:
        await callback.answer("参数解析失败", show_alert=True)
        return
    repo = chat_repo or default_chat_repo
    chat = await _get_chat_or_alert(callback, session, chat_id, repo)
    if not chat:
        return

    label, hint = LLM_CONFIG_FIELDS[key]
    # 切换字段时保留草稿：state.clear() 会清空 llm_draft，先取出来再写回去
    data = await state.get_data()
    draft = data.get("llm_draft")
    await state.clear()
    await state.set_state(AdminPanelInputState.waiting_config_value)
    await state.update_data(
        panel_chat_id=chat_id,
        config_key=key,
        config_scope="llm_config",
        llm_draft=draft or {},
    )
    await _edit_panel(
        callback,
        f"🤖 **{label}**\n\n{hint}\n发送 /cancel 可取消。",
        InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="🔙 返回", callback_data=f"adm:llmmenu:{chat_id}"
                    )
                ]
            ]
        ),
    )
    await callback.answer()


async def handle_llm_field_input(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
    chat_id: int,
    key: str,
    chat_repo: ChatRepository | None = None,
) -> None:
    """处理 LLM 配置项的文本输入：字段级校验后写入草稿，重发菜单（保持输入状态可连续改同一项）"""
    bot = message.bot
    ok, value = _parse_llm_field_value(key, message.text or "")
    if not ok:
        await safe_send_message(
            bot,
            message.chat.id,
            f"❌ {value}\n请重新发送，或发送 /cancel 取消。",
            reply_to_message_id=message.message_id,
        )
        return
    if key in _KEY_FIELDS:
        # Key 明文阅后即焚
        try:
            await message.delete()
        except Exception:
            pass
    data = await state.get_data()
    draft = dict(data.get("llm_draft") or {})
    draft[key] = value
    await state.update_data(llm_draft=draft)

    repo = chat_repo or default_chat_repo
    text, kb = await _render_llm_menu(state, session, chat_id, repo)
    await bot.send_message(
        chat_id=message.chat.id,
        text=markdown_to_telegram_html(text),
        parse_mode="HTML",
        reply_markup=kb,
    )


@admin_router.callback_query(F.data.startswith("adm:llmsave:"), SuperAdminFilter())
async def cb_llm_save(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    chat_repo: ChatRepository | None = None,
) -> None:
    """统一保存：完整性校验 → 连通性测试 → 加密入库"""
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer("参数解析失败", show_alert=True)
        return
    repo = chat_repo or default_chat_repo
    data = await state.get_data()
    draft = dict(data.get("llm_draft") or {})
    row = await repo.get_llm_config(session, chat_id)
    if row is None and not draft:
        await callback.answer("没有可保存的内容", show_alert=True)
        return

    merged = _merge_config(row, draft)
    try:
        validate_llm_config_fields(merged)
    except LLMConfigValidationError as exc:
        await callback.answer(f"校验失败：{exc}", show_alert=True)
        return

    # 取明文 key（草稿优先，否则解密已保存）
    try:
        if draft.get("api_key") is not None:
            api_key_plain = draft["api_key"]
        elif row:
            api_key_plain = decrypt_api_key(row.api_key_enc)
        else:
            api_key_plain = None
        vision_custom = _vision_customized(merged)
        if vision_custom:
            if draft.get("vision_api_key") is not None:
                vision_key_plain = draft["vision_api_key"]
            elif row and row.vision_api_key_enc:
                vision_key_plain = decrypt_api_key(row.vision_api_key_enc)
            else:
                vision_key_plain = None
        else:
            vision_key_plain = None
        scorer_custom = is_scorer_customized(merged)
        if scorer_custom:
            if draft.get("scorer_api_key") is not None:
                scorer_key_plain = draft["scorer_api_key"]
            elif row and row.scorer_api_key_enc:
                scorer_key_plain = decrypt_api_key(row.scorer_api_key_enc)
            else:
                scorer_key_plain = None
        else:
            scorer_key_plain = None
    except LLMConfigError as exc:
        await callback.answer(str(exc), show_alert=True)
        return

    # 慢操作前只 answer 一次（立刻消除 loading）；之后所有状态走面板文本，
    # 避免连通性测试耗时过长导致 query 过期、answer 抛 "query is too old"
    await callback.answer()
    menu_text, menu_kb = await _render_llm_menu(state, session, chat_id, repo)
    await _edit_panel(
        callback,
        "⏳ 正在做连通性测试（最多约 45 秒）…\n\n" + menu_text,
        menu_kb,
    )
    try:
        await test_llm_triple(
            merged["model"].strip(), api_key_plain, merged["api_base"].strip(), "主模型"
        )
        if vision_custom:
            await test_llm_triple(
                merged["vision_model"].strip(),
                vision_key_plain,
                (merged.get("vision_api_base") or "").strip() or None,
                "视觉模型",
            )
        if scorer_custom:
            await test_llm_triple(
                merged["scorer_model"].strip(),
                scorer_key_plain,
                merged["scorer_api_base"].strip(),
                "打分模型",
            )
    except LLMConfigValidationError as exc:
        menu_text, menu_kb = await _render_llm_menu(state, session, chat_id, repo)
        await _edit_panel(callback, f"❌ 测试失败：{exc}\n\n{menu_text}", menu_kb)
        return

    # 组装入库（key 加密）
    try:
        if draft.get("api_key") is not None:
            api_key_enc = encrypt_api_key(draft["api_key"])
        else:
            api_key_enc = row.api_key_enc
        if vision_custom:
            if draft.get("vision_api_key") is not None:
                vision_key_enc = encrypt_api_key(draft["vision_api_key"])
            else:
                vision_key_enc = row.vision_api_key_enc
        else:
            vision_key_enc = None
        if scorer_custom:
            if draft.get("scorer_api_key") is not None:
                scorer_key_enc = encrypt_api_key(draft["scorer_api_key"])
            else:
                scorer_key_enc = row.scorer_api_key_enc
        else:
            scorer_key_enc = None
    except LLMConfigValidationError as exc:
        menu_text, menu_kb = await _render_llm_menu(state, session, chat_id, repo)
        await _edit_panel(callback, f"❌ 保存失败：{exc}\n\n{menu_text}", menu_kb)
        return

    kwargs = {
        "model": merged["model"].strip(),
        "api_key_enc": api_key_enc,
        "api_base": merged["api_base"].strip(),
        "reasoning_effort": (merged.get("reasoning_effort") or "").strip().lower()
        or None,
    }
    if vision_custom:
        kwargs.update(
            {
                "vision_mode": (merged.get("vision_mode") or "").strip().lower()
                or "auto",
                "vision_model": merged["vision_model"].strip(),
                "vision_api_key_enc": vision_key_enc,
                "vision_api_base": (merged.get("vision_api_base") or "").strip()
                or None,
                "vision_timeout": float(merged["vision_timeout"])
                if merged.get("vision_timeout")
                else 30.0,
            }
        )
    else:
        # 修饰字段独立保留：只填 vision_mode/timeout 时也不应静默丢失；
        # 运行时无 vision_model 则整个视觉子集不生效
        kwargs.update(
            {
                "vision_mode": (merged.get("vision_mode") or "").strip().lower()
                or None,
                "vision_model": None,
                "vision_api_key_enc": None,
                "vision_api_base": None,
                "vision_timeout": float(merged["vision_timeout"])
                if merged.get("vision_timeout")
                else None,
            }
        )
    if scorer_custom:
        kwargs.update(
            {
                "scorer_model": merged["scorer_model"].strip(),
                "scorer_api_key_enc": scorer_key_enc,
                "scorer_api_base": merged["scorer_api_base"].strip(),
                "scorer_reasoning_effort": (
                    (merged.get("scorer_reasoning_effort") or "").strip().lower()
                    or None
                ),
            }
        )
    else:
        # scorer_reasoning_effort 独立保留：只填思考等级时不静默丢失
        kwargs.update(
            {
                "scorer_model": None,
                "scorer_api_key_enc": None,
                "scorer_api_base": None,
                "scorer_reasoning_effort": (
                    (merged.get("scorer_reasoning_effort") or "").strip().lower()
                    or None
                ),
            }
        )
    await repo.upsert_llm_config(session, chat_id, **kwargs)
    await session.commit()
    await state.clear()

    text, kb = await _render_llm_menu(state, session, chat_id, repo)
    await _edit_panel(callback, "✅ 已保存并通过连通性测试。\n\n" + text, kb)


@admin_router.callback_query(F.data.startswith("adm:llmreset:"), SuperAdminFilter())
async def cb_llm_reset(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    chat_repo: ChatRepository | None = None,
) -> None:
    """删除按群 LLM 配置，恢复全局默认"""
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer("参数解析失败", show_alert=True)
        return
    repo = chat_repo or default_chat_repo
    deleted = await repo.delete_llm_config(session, chat_id)
    await session.commit()
    await state.clear()

    text, kb = await _render_llm_menu(state, session, chat_id, repo)
    msg = "🧹 已恢复全局默认配置。" if deleted else "本来就是全局默认配置，无需恢复。"
    await _edit_panel(callback, f"{msg}\n\n{text}", kb)
    await callback.answer()
