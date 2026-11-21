"""超管私聊控制台：🌐 模型供应商与模型注册表的 FSM 文本输入处理模块。"""

import html

from aiogram.fsm.context import FSMContext
from aiogram.types import Message
from sqlalchemy.exc import IntegrityError

from src.bot.utils.sender import safe_send_message
from src.db.repositories.llm import LLMRepository
from src.db.repositories.llm import llm_repo as default_llm_repo
from src.db.session import SessionFactory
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
from .utils import _send_panel_message


async def _send_panel_reply(message: Message, text: str, reply_markup) -> None:
    """统一以 HTML 格式回发配置结果面板，避免各输入分支重复 send_message 样板。"""
    await _send_panel_message(
        message.bot,
        message.chat.id,
        text,
        reply_markup=reply_markup,
        is_html=True,
    )


async def _delete_secret_input_safe(message: Message) -> None:
    try:
        await message.delete()
    except Exception:
        pass


async def _handle_add_provider_input(
    message: Message, state: FSMContext, session_factory: SessionFactory, repo: LLMRepository
) -> None:
    """处理新增供应商的 3 行文本输入（含 Key 自动撤回）"""
    await _delete_secret_input_safe(message)
    lines = [ln.strip() for ln in (message.text or "").strip().splitlines() if ln.strip()]
    if len(lines) < 3:
        await safe_send_message(
            message.bot,
            message.chat.id,
            "❌ 格式不正确：请分 3 行发送（第1行名称、第2行 API Base、第3行 API Key），或发送 /cancel 取消。",
            parse_mode=None,
        )
        return
    name, api_base, api_key = lines[0], lines[1], lines[2]
    try:
        validate_provider_fields(name, api_base, api_key)
        key_enc = encrypt_api_key(api_key)
    except LLMConfigValidationError as exc:
        await safe_send_message(message.bot, message.chat.id, f"❌ {exc}", parse_mode=None)
        return
    async with session_factory() as session:
        existing = await repo.get_provider_by_name(session, name)
    if existing:
        await safe_send_message(message.bot, message.chat.id, f"❌ 供应商 {name} 已存在。", parse_mode=None)
        return
    try:
        async with session_factory.begin() as session:
            provider = await repo.create_provider(session, name, api_base, key_enc)
    except IntegrityError:
        # 并发重名：预检通过后另一方先写入，唯一约束触发回滚；给友好提示并清掉 FSM，
        # 否则下一条消息仍会被当作本次新增输入消费。
        await safe_send_message(
            message.bot, message.chat.id,
            f"❌ 供应商 {name} 已存在（可能刚刚被其他管理员创建），请刷新面板后查看。",
            parse_mode=None,
        )
        await state.clear()
        return
    await state.clear()
    async with session_factory() as session:
        fresh = await repo.get_provider(session, provider.id)
        panel = (
            f"✅ 供应商 <b>{html.escape(fresh.name)}</b> 已创建！\n\n{_render_provider_text(fresh)}",
            _build_provider_keyboard(fresh),
        ) if fresh else None
    if panel:
        await _send_panel_reply(message, *panel)


def _build_provider_updates(key: str, raw: str) -> dict:
    """将供应商单字段编辑输入转换为 update_provider 字典并完成格式校验/加密。"""
    if key == "edit_provider_name":
        return {"name": raw}
    if key == "edit_provider_base":
        if not raw.startswith(("http://", "https://")):
            raise LLMConfigValidationError("API Base 必须以 http:// 或 https:// 开头")
        return {"api_base": raw}
    if key == "edit_provider_key":
        return {"api_key_enc": encrypt_api_key(raw)}
    return {}


async def _handle_edit_provider_input(
    message: Message, state: FSMContext, session_factory: SessionFactory, repo: LLMRepository, key: str, provider_id: int
) -> None:
    """处理修改供应商名称 / API Base / API Key 的输入"""
    raw = (message.text or "").strip()
    if key == "edit_provider_key":
        await _delete_secret_input_safe(message)
    if not raw:
        await safe_send_message(message.bot, message.chat.id, "❌ 内容不能为空。", parse_mode=None)
        return
    try:
        updates = _build_provider_updates(key, raw)
    except LLMConfigValidationError as exc:
        await safe_send_message(message.bot, message.chat.id, f"❌ {exc}", parse_mode=None)
        return
    async with session_factory.begin() as session:
        await repo.update_provider(session, provider_id, **updates)
    await state.clear()
    async with session_factory() as session:
        provider = await repo.get_provider(session, provider_id)
        panel = ("✅ 供应商信息已更新！\n\n" + _render_provider_text(provider), _build_provider_keyboard(provider)) if provider else None
    if panel:
        await _send_panel_reply(message, *panel)


async def _handle_add_model_input(
    message: Message, state: FSMContext, session_factory: SessionFactory, repo: LLMRepository, provider_id: int
) -> None:
    """处理新增模型输入：支持 `model_key` 或 `model_key | display_name`"""
    raw = (message.text or "").strip()
    if not raw:
        await safe_send_message(message.bot, message.chat.id, "❌ 模型标识不能为空。", parse_mode=None)
        return
    m_key, disp = ([p.strip() for p in raw.split("|", 1)] if "|" in raw else [raw, raw])
    if not m_key:
        await safe_send_message(message.bot, message.chat.id, "❌ 模型标识不能为空。", parse_mode=None)
        return
    try:
        async with session_factory.begin() as session:
            model = await repo.create_model(session, provider_id=provider_id, model_key=m_key, display_name=disp or m_key)
    except IntegrityError:
        # 并发重名：(provider_id, model_key) 唯一约束触发回滚；给友好提示并清掉 FSM，
        # 否则下一条消息仍会被当作本次新增输入消费。
        await safe_send_message(
            message.bot, message.chat.id,
            f"❌ 模型 {m_key} 已存在（可能刚刚被其他管理员创建），请刷新面板后查看。",
            parse_mode=None,
        )
        await state.clear()
        return
    await state.clear()
    async with session_factory() as session:
        fresh = await repo.get_model(session, model.id)
        panel = (
            f"✅ 模型 <b>{html.escape(fresh.display_name)}</b> 已创建！可继续切换能力或设置 Credits 单价：\n\n{_render_model_text(fresh)}",
            _build_model_keyboard(fresh),
        ) if fresh else None
    if panel:
        await _send_panel_reply(message, *panel)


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
    message: Message, state: FSMContext, session_factory: SessionFactory, repo: LLMRepository, key: str, model_id: int
) -> None:
    """处理修改模型显示名称与三档积分单价输入"""
    raw = (message.text or "").strip()
    if key == "edit_model_name":
        if not raw:
            await safe_send_message(message.bot, message.chat.id, "❌ 名称不能为空。", parse_mode=None)
            return
        updates = {"display_name": raw}
    else:
        ok, price_val, err = _parse_price_input(raw, allow_clear=(key == "edit_model_cache_price"))
        if not ok:
            await safe_send_message(message.bot, message.chat.id, f"❌ {err}", parse_mode=None)
            return
        field_map = {
            "edit_model_input_price": "input_price_per_m",
            "edit_model_cache_price": "cached_input_price_per_m",
            "edit_model_output_price": "output_price_per_m",
        }
        updates = {field_map[key]: price_val}
    async with session_factory.begin() as session:
        await repo.update_model(session, model_id, **updates)
    await state.clear()
    async with session_factory() as session:
        fresh = await repo.get_model(session, model_id)
        panel = ("✅ 模型配置已更新！\n\n" + _render_model_text(fresh), _build_model_keyboard(fresh)) if fresh else None
    if panel:
        await _send_panel_reply(message, *panel)


_EDIT_PROVIDER_KEYS = frozenset({"edit_provider_name", "edit_provider_base", "edit_provider_key"})
_EDIT_MODEL_KEYS = frozenset(
    {"edit_model_name", "edit_model_input_price", "edit_model_cache_price", "edit_model_output_price"}
)


async def handle_llm_hub_input(
    message: Message,
    state: FSMContext,
    session_factory: SessionFactory,
    llm_repository: LLMRepository = default_llm_repo,
) -> None:
    """统一分发「🌐 模型与供应商」面板的文本输入"""
    data = await state.get_data()
    key = data.get("config_key")
    if key == "add_provider":
        await _handle_add_provider_input(message, state, session_factory, llm_repository)
        return
    if key in _EDIT_PROVIDER_KEYS and data.get("provider_id"):
        await _handle_edit_provider_input(message, state, session_factory, llm_repository, key, int(data["provider_id"]))
        return
    if key == "add_model" and data.get("provider_id"):
        await _handle_add_model_input(message, state, session_factory, llm_repository, int(data["provider_id"]))
        return
    if key in _EDIT_MODEL_KEYS and data.get("model_id"):
        await _handle_edit_model_input(message, state, session_factory, llm_repository, key, int(data["model_id"]))
