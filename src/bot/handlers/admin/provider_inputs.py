"""超管私聊控制台：🌐 模型供应商与模型注册表的 FSM 文本输入处理模块。"""

from aiogram.fsm.context import FSMContext
from aiogram.types import Message
from sqlalchemy.ext.asyncio import AsyncSession

from src.bot.utils.sender import markdown_to_telegram_html, safe_send_message
from src.db.repositories.llm import LLMRepository
from src.db.repositories.llm import llm_repo as default_llm_repo
from src.services.llm_config import (
    LLMConfigValidationError,
    encrypt_api_key,
    validate_provider_fields,
)

from .llm_keyboards import (
    _build_model_keyboard,
    _build_provider_keyboard,
    _render_model_text,
    _render_provider_text,
)


async def _handle_add_provider_input(
    message: Message, state: FSMContext, session: AsyncSession, repo: LLMRepository
) -> None:
    """处理新增供应商的 3 行文本输入（含 Key 自动撤回）"""
    try:
        await message.delete()
    except Exception:
        pass
    lines = [
        ln.strip() for ln in (message.text or "").strip().splitlines() if ln.strip()
    ]
    if len(lines) < 3:
        await safe_send_message(
            message.bot,
            message.chat.id,
            "❌ 格式不正确：请分 3 行发送（第1行名称、第2行 API Base、第3行 API Key），或发送 /cancel 取消。",
        )
        return
    name, api_base, api_key = lines[0], lines[1], lines[2]
    try:
        validate_provider_fields(name, api_base, api_key)
        key_enc = encrypt_api_key(api_key)
    except LLMConfigValidationError as exc:
        await safe_send_message(message.bot, message.chat.id, f"❌ {exc}")
        return
    existing = await repo.get_provider_by_name(session, name)
    if existing:
        await safe_send_message(
            message.bot, message.chat.id, f"❌ 供应商 `{name}` 已存在。"
        )
        return
    provider = await repo.create_provider(session, name, api_base, key_enc)
    await session.commit()
    await state.clear()
    fresh = await repo.get_provider(session, provider.id)
    if fresh:
        await message.bot.send_message(
            chat_id=message.chat.id,
            text=markdown_to_telegram_html(
                f"✅ 供应商 **{fresh.name}** 已创建！\n\n" + _render_provider_text(fresh)
            ),
            parse_mode="HTML",
            reply_markup=_build_provider_keyboard(fresh),
        )


async def _handle_edit_provider_input(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
    repo: LLMRepository,
    key: str,
    provider_id: int,
) -> None:
    """处理修改供应商名称 / API Base / API Key 的输入"""
    raw = (message.text or "").strip()
    if key == "edit_provider_key":
        try:
            await message.delete()
        except Exception:
            pass
    if not raw:
        await safe_send_message(message.bot, message.chat.id, "❌ 内容不能为空。")
        return
    try:
        if key == "edit_provider_name":
            await repo.update_provider(session, provider_id, name=raw)
        elif key == "edit_provider_base":
            if not raw.startswith(("http://", "https://")):
                raise LLMConfigValidationError(
                    "API Base 必须以 http:// 或 https:// 开头"
                )
            await repo.update_provider(session, provider_id, api_base=raw)
        elif key == "edit_provider_key":
            await repo.update_provider(
                session, provider_id, api_key_enc=encrypt_api_key(raw)
            )
    except LLMConfigValidationError as exc:
        await safe_send_message(message.bot, message.chat.id, f"❌ {exc}")
        return
    await session.commit()
    await state.clear()
    provider = await repo.get_provider(session, provider_id)
    if provider:
        await message.bot.send_message(
            chat_id=message.chat.id,
            text=markdown_to_telegram_html(
                "✅ 供应商信息已更新！\n\n" + _render_provider_text(provider)
            ),
            parse_mode="HTML",
            reply_markup=_build_provider_keyboard(provider),
        )


async def _handle_add_model_input(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
    repo: LLMRepository,
    provider_id: int,
) -> None:
    """处理新增模型输入：支持 `model_key` 或 `model_key | display_name`"""
    raw = (message.text or "").strip()
    if not raw:
        await safe_send_message(message.bot, message.chat.id, "❌ 模型标识不能为空。")
        return
    if "|" in raw:
        m_key, disp = [p.strip() for p in raw.split("|", 1)]
    else:
        m_key, disp = raw, raw
    if not m_key:
        await safe_send_message(message.bot, message.chat.id, "❌ 模型标识不能为空。")
        return
    model = await repo.create_model(
        session, provider_id=provider_id, model_key=m_key, display_name=disp or m_key
    )
    await session.commit()
    await state.clear()
    fresh = await repo.get_model(session, model.id)
    if fresh:
        await message.bot.send_message(
            chat_id=message.chat.id,
            text=markdown_to_telegram_html(
                f"✅ 模型 **{fresh.display_name}** 已创建！可继续切换能力或设置 Credits 单价：\n\n"
                + _render_model_text(fresh)
            ),
            parse_mode="HTML",
            reply_markup=_build_model_keyboard(fresh),
        )


def _parse_price_input(
    raw: str, allow_clear: bool = False
) -> tuple[bool, float | None, str]:
    """解析价格输入：返回 (ok, price, err_msg)"""
    t = raw.strip()
    if allow_clear and t in ("-", "－", "无", "clear", "清除"):
        return True, None, ""
    try:
        val = float(t)
    except ValueError:
        return False, None, "请输入非负数字"
    if val < 0:
        return False, None, "单价不能为负数"
    return True, val, ""


async def _handle_edit_model_input(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
    repo: LLMRepository,
    key: str,
    model_id: int,
) -> None:
    """处理修改模型显示名称与三档积分单价输入"""
    raw = (message.text or "").strip()
    if key == "edit_model_name":
        if not raw:
            await safe_send_message(message.bot, message.chat.id, "❌ 名称不能为空。")
            return
        await repo.update_model(session, model_id, display_name=raw)
    else:
        allow_clear = key == "edit_model_cache_price"
        ok, price_val, err = _parse_price_input(raw, allow_clear=allow_clear)
        if not ok:
            await safe_send_message(message.bot, message.chat.id, f"❌ {err}")
            return
        field_map = {
            "edit_model_input_price": "input_price_per_m",
            "edit_model_cache_price": "cached_input_price_per_m",
            "edit_model_output_price": "output_price_per_m",
        }
        await repo.update_model(session, model_id, **{field_map[key]: price_val})
    await session.commit()
    await state.clear()
    fresh = await repo.get_model(session, model_id)
    if fresh:
        await message.bot.send_message(
            chat_id=message.chat.id,
            text=markdown_to_telegram_html(
                "✅ 模型配置已更新！\n\n" + _render_model_text(fresh)
            ),
            parse_mode="HTML",
            reply_markup=_build_model_keyboard(fresh),
        )


async def handle_llm_hub_input(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
    llm_repository: LLMRepository | None = None,
) -> None:
    """统一分发「🌐 模型与供应商」面板的文本输入"""
    data = await state.get_data()
    key = data.get("config_key")
    repo = llm_repository or default_llm_repo
    if key == "add_provider":
        await _handle_add_provider_input(message, state, session, repo)
    elif key in ("edit_provider_name", "edit_provider_base", "edit_provider_key"):
        pid = data.get("provider_id")
        if pid:
            await _handle_edit_provider_input(
                message, state, session, repo, key, int(pid)
            )
    elif key == "add_model":
        pid = data.get("provider_id")
        if pid:
            await _handle_add_model_input(message, state, session, repo, int(pid))
    elif key in (
        "edit_model_name",
        "edit_model_input_price",
        "edit_model_cache_price",
        "edit_model_output_price",
    ):
        mid = data.get("model_id")
        if mid:
            await _handle_edit_model_input(
                message, state, session, repo, key, int(mid)
            )
