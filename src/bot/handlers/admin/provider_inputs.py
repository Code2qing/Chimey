"""超管私聊控制台：🌐 模型供应商与模型注册表的 FSM 文本输入处理模块。"""

import html
from typing import Any

from aiogram.fsm.context import FSMContext
from aiogram.types import Message
from sqlalchemy.exc import IntegrityError

from src.bot.utils.sender import safe_send_message
from src.db.models import ChatLLMConfig
from src.db.repositories.llm import LLMRepository
from src.db.repositories.llm import llm_repo as default_llm_repo
from src.db.session import SessionFactory
from src.i18n import resolve_admin_locale, t
from src.services.billing import GLOBAL_CONFIG_CHAT_ID
from src.services.llm import DEFAULT_LLM_PROTOCOL
from src.services.llm_config import (
    LLMConfigError,
    LLMConfigValidationError,
    decrypt_api_key,
    encrypt_api_key,
    fetch_provider_models,
    test_llm_triple,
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


async def _persist_new_provider(
    message: Message,
    state: FSMContext,
    session_factory: SessionFactory,
    repo: LLMRepository,
    *,
    name: str,
    api_base: str,
    api_key: str,
    protocol: str,
    locale: str | None = None,
) -> None:
    try:
        validate_provider_fields(name, api_base, api_key, protocol=protocol, locale=locale)
        key_enc = encrypt_api_key(api_key)
    except LLMConfigValidationError as exc:
        await safe_send_message(message.bot, message.chat.id, f"❌ {exc}", parse_mode=None)
        return
    async with session_factory() as session:
        existing = await repo.get_provider_by_name(session, name)
    if existing:
        await safe_send_message(
            message.bot, message.chat.id, t("adm.llm.in.prov_exists", locale, name=name), parse_mode=None
        )
        return
    try:
        async with session_factory.begin() as session:
            provider = await repo.create_provider(
                session, name, api_base, key_enc, protocol=protocol
            )
    except IntegrityError:
        await safe_send_message(
            message.bot,
            message.chat.id,
            t("adm.llm.in.prov_race", locale, name=name),
            parse_mode=None,
        )
        await state.clear()
        return

    await state.clear()
    try:
        models = await fetch_provider_models(
            api_base=api_base, api_key=api_key, protocol=protocol, timeout=8.0, locale=locale
        )
        probe_note = t("adm.llm.in.probe_ok", locale, count=len(models))
    except LLMConfigValidationError:
        probe_note = t("adm.llm.in.probe_fallback", locale)

    async with session_factory() as session:
        fresh = await repo.get_provider(session, provider.id)
        panel = (
            f"{t('adm.llm.in.prov_created', locale, name=html.escape(fresh.name), probe_note=probe_note)}\n\n"
            f"{_render_provider_text(fresh, locale=locale)}",
            _build_provider_keyboard(fresh, locale=locale),
        ) if fresh else None
    if panel:
        await _send_panel_reply(message, *panel)


async def _handle_add_provider_input(
    message: Message,
    state: FSMContext,
    session_factory: SessionFactory,
    repo: LLMRepository,
    protocol: str = DEFAULT_LLM_PROTOCOL,
    *,
    locale: str | None = None,
) -> None:
    """处理自定义新增供应商的 3 行文本输入（含 Key 自动撤回）。"""
    await _delete_secret_input_safe(message)
    lines = [ln.strip() for ln in (message.text or "").strip().splitlines() if ln.strip()]
    if len(lines) < 3:
        await safe_send_message(
            message.bot, message.chat.id, t("adm.llm.in.err_3lines", locale), parse_mode=None
        )
        return
    await _persist_new_provider(
        message,
        state,
        session_factory,
        repo,
        name=lines[0],
        api_base=lines[1],
        api_key=lines[2],
        protocol=protocol,
        locale=locale,
    )


async def _handle_add_provider_preset_input(
    message: Message,
    state: FSMContext,
    session_factory: SessionFactory,
    repo: LLMRepository,
    data: dict[str, Any],
    *,
    locale: str | None = None,
) -> None:
    """处理厂商预设快速建档输入（1 行 API Key 或 2 行 名称+API Key）。"""
    await _delete_secret_input_safe(message)
    lines = [ln.strip() for ln in (message.text or "").strip().splitlines() if ln.strip()]
    if not lines:
        await safe_send_message(
            message.bot, message.chat.id, t("adm.llm.in.err_key_req", locale), parse_mode=None
        )
        return
    if len(lines) == 1:
        name = str(data.get("preset_name") or "").strip()
        api_key = lines[0]
    else:
        name, api_key = lines[0], lines[1]
    api_base = str(data.get("preset_api_base") or "").strip()
    protocol = str(data.get("preset_protocol") or DEFAULT_LLM_PROTOCOL).strip()
    await _persist_new_provider(
        message,
        state,
        session_factory,
        repo,
        name=name,
        api_base=api_base,
        api_key=api_key,
        protocol=protocol,
        locale=locale,
    )


def _build_provider_updates(key: str, raw: str, *, locale: str | None = None) -> dict:
    """将供应商单字段编辑输入转换为 update_provider 字典并完成格式校验/加密。"""
    if key == "edit_provider_name":
        return {"name": raw}
    if key == "edit_provider_base":
        if not raw.startswith(("http://", "https://")):
            raise LLMConfigValidationError(t("adm.llm.in.err_base_scheme", locale))
        return {"api_base": raw}
    if key == "edit_provider_key":
        return {"api_key_enc": encrypt_api_key(raw)}
    return {}


async def _handle_edit_provider_input(
    message: Message,
    state: FSMContext,
    session_factory: SessionFactory,
    repo: LLMRepository,
    key: str,
    provider_id: int,
    *,
    locale: str | None = None,
) -> None:
    """处理修改供应商名称 / API Base / API Key 的输入。"""
    raw = (message.text or "").strip()
    if key == "edit_provider_key":
        await _delete_secret_input_safe(message)
    if not raw:
        await safe_send_message(message.bot, message.chat.id, t("adm.llm.in.err_empty", locale), parse_mode=None)
        return
    try:
        updates = _build_provider_updates(key, raw, locale=locale)
    except LLMConfigValidationError as exc:
        await safe_send_message(message.bot, message.chat.id, f"❌ {exc}", parse_mode=None)
        return
    try:
        async with session_factory.begin() as session:
            await repo.update_provider(session, provider_id, **updates)
    except IntegrityError:
        await safe_send_message(
            message.bot, message.chat.id, t("adm.llm.in.err_prov_dup", locale, name=raw), parse_mode=None
        )
        return
    await state.clear()
    async with session_factory() as session:
        provider = await repo.get_provider(session, provider_id)
        panel = (
            f"{t('adm.llm.in.prov_updated', locale)}\n\n{_render_provider_text(provider, locale=locale)}",
            _build_provider_keyboard(provider, locale=locale),
        ) if provider else None
    if panel:
        await _send_panel_reply(message, *panel)


def _parse_add_model_spec(raw: str, *, locale: str | None = None) -> dict[str, Any]:
    """解析 `model_key [| display_name [| vision,reasoning [| in,cache,out]]]`。"""
    parts = [p.strip() for p in raw.split("|")]
    model_key = parts[0] if parts else ""
    if not model_key:
        raise LLMConfigValidationError(t("adm.llm.in.err_model_key_empty", locale))
    display_name = parts[1] if len(parts) >= 2 and parts[1] else model_key
    supports_vision = False
    supports_reasoning = False
    if len(parts) >= 3 and parts[2]:
        tags = {tok.strip().lower() for tok in parts[2].replace("，", ",").split(",") if tok.strip()}
        supports_vision = bool(tags & {"vision", "v", "多模态", "视觉"})
        supports_reasoning = bool(tags & {"reasoning", "r", "思考", "推理"})
    in_price, cache_price, out_price = 0.0, None, 0.0
    if len(parts) >= 4 and parts[3]:
        nums = [x.strip() for x in parts[3].replace("，", ",").split(",")]
        if len(nums) != 3:
            raise LLMConfigValidationError(t("adm.llm.in.err_price_3nums", locale))
        ok_in, v_in, err_in = _parse_price_input(nums[0], allow_clear=False, locale=locale)
        ok_ca, v_ca, err_ca = _parse_price_input(nums[1], allow_clear=True, locale=locale)
        ok_out, v_out, err_out = _parse_price_input(nums[2], allow_clear=False, locale=locale)
        if not (ok_in and ok_ca and ok_out):
            raise LLMConfigValidationError(err_in or err_ca or err_out or t("adm.llm.in.err_price_fmt", locale))
        in_price, cache_price, out_price = float(v_in or 0.0), v_ca, float(v_out or 0.0)
    return {
        "model_key": model_key,
        "display_name": display_name,
        "supports_vision": supports_vision,
        "supports_reasoning": supports_reasoning,
        "input_price_per_m": in_price,
        "cached_input_price_per_m": cache_price,
        "output_price_per_m": out_price,
    }


async def _handle_add_model_input(
    message: Message,
    state: FSMContext,
    session_factory: SessionFactory,
    repo: LLMRepository,
    provider_id: int,
    *,
    auto_test: bool = False,
    locale: str | None = None,
) -> None:
    """处理新增模型输入：支持一步填写 model_key / 显示名 / 能力标签 / 三档单价，并可选自动测连通。"""
    raw = (message.text or "").strip()
    try:
        spec = _parse_add_model_spec(raw, locale=locale)
    except LLMConfigValidationError as exc:
        await safe_send_message(message.bot, message.chat.id, f"❌ {exc}", parse_mode=None)
        return
    try:
        async with session_factory.begin() as session:
            model = await repo.create_model(session, provider_id=provider_id, **spec)
    except IntegrityError:
        await safe_send_message(
            message.bot,
            message.chat.id,
            t("adm.llm.in.model_race", locale, key=spec["model_key"]),
            parse_mode=None,
        )
        await state.clear()
        return
    await state.clear()
    show_set_global_main = False
    async with session_factory() as session:
        fresh = await repo.get_model(session, model.id)
        if fresh is not None:
            try:
                binding = await repo.get_binding(session, GLOBAL_CONFIG_CHAT_ID)
                show_set_global_main = binding is None or (
                    isinstance(binding, ChatLLMConfig) and binding.main_model_id is None
                )
            except Exception:
                show_set_global_main = False
    if fresh is None:
        return
    test_note = ""
    if auto_test and fresh.provider is not None:
        try:
            api_key = decrypt_api_key(fresh.provider.api_key_enc, locale=locale)
            proto = getattr(fresh.provider, "protocol", DEFAULT_LLM_PROTOCOL) or DEFAULT_LLM_PROTOCOL
            await test_llm_triple(
                fresh.model_key,
                api_key,
                fresh.provider.api_base,
                fresh.display_name,
                protocol=proto,
                locale=locale,
            )
            test_note = t("adm.llm.in.autotest_ok", locale)
        except (LLMConfigError, LLMConfigValidationError) as exc:
            test_note = t("adm.llm.in.autotest_fail", locale, err=html.escape(str(exc)))
    bind_tip = t("adm.llm.in.bind_main_tip", locale) if show_set_global_main else ""
    await _send_panel_reply(
        message,
        f"{t('adm.llm.in.model_created', locale, name=html.escape(fresh.display_name), test_note=test_note, bind_tip=bind_tip)}\n\n"
        f"{_render_model_text(fresh, locale=locale)}",
        _build_model_keyboard(fresh, show_set_global_main=show_set_global_main, locale=locale),
    )


def _parse_price_input(
    raw: str, allow_clear: bool = False, *, locale: str | None = None
) -> tuple[bool, float | None, str]:
    """解析价格输入：返回 (ok, price, err_msg)"""
    val_str = raw.strip()
    if allow_clear and val_str in ("-", "－", "无", "clear", "清除", "none", "None"):
        return True, None, ""
    try:
        val = float(val_str)
    except ValueError:
        return False, None, t("adm.llm.in.err_price_num", locale)
    if val < 0:
        return False, None, t("adm.llm.in.err_price_neg", locale)
    return True, val, ""


async def _handle_edit_model_input(
    message: Message,
    state: FSMContext,
    session_factory: SessionFactory,
    repo: LLMRepository,
    key: str,
    model_id: int,
    *,
    locale: str | None = None,
) -> None:
    """处理修改模型显示名称、model_key 与三档积分单价输入。"""
    raw = (message.text or "").strip()
    if key == "edit_model_name":
        if not raw:
            await safe_send_message(message.bot, message.chat.id, t("adm.llm.in.err_name_empty", locale), parse_mode=None)
            return
        updates = {"display_name": raw}
    elif key == "edit_model_key":
        if not raw:
            await safe_send_message(message.bot, message.chat.id, t("adm.llm.in.err_key_empty", locale), parse_mode=None)
            return
        updates = {"model_key": raw}
    else:
        ok, price_val, err = _parse_price_input(
            raw, allow_clear=(key == "edit_model_cache_price"), locale=locale
        )
        if not ok:
            await safe_send_message(message.bot, message.chat.id, f"❌ {err}", parse_mode=None)
            return
        field_map = {
            "edit_model_input_price": "input_price_per_m",
            "edit_model_cache_price": "cached_input_price_per_m",
            "edit_model_output_price": "output_price_per_m",
        }
        updates = {field_map[key]: price_val}
    try:
        async with session_factory.begin() as session:
            await repo.update_model(session, model_id, **updates)
    except IntegrityError:
        await safe_send_message(
            message.bot, message.chat.id, t("adm.llm.in.err_key_dup", locale, key=raw), parse_mode=None
        )
        return
    await state.clear()
    async with session_factory() as session:
        fresh = await repo.get_model(session, model_id)
        panel = (
            f"{t('adm.llm.in.model_updated', locale)}\n\n{_render_model_text(fresh, locale=locale)}",
            _build_model_keyboard(fresh, locale=locale),
        ) if fresh else None
    if panel:
        await _send_panel_reply(message, *panel)


_EDIT_PROVIDER_KEYS = frozenset({"edit_provider_name", "edit_provider_base", "edit_provider_key"})
_EDIT_MODEL_KEYS = frozenset(
    {
        "edit_model_name",
        "edit_model_key",
        "edit_model_input_price",
        "edit_model_cache_price",
        "edit_model_output_price",
    }
)


async def handle_llm_hub_input(
    message: Message,
    state: FSMContext,
    session_factory: SessionFactory,
    llm_repository: LLMRepository = default_llm_repo,
) -> None:
    """统一分发「🌐 模型与供应商」面板的文本输入。"""
    locale = resolve_admin_locale(message)
    data = await state.get_data()
    key = data.get("config_key")
    if key == "add_provider_preset":
        await _handle_add_provider_preset_input(
            message, state, session_factory, llm_repository, data, locale=locale
        )
        return
    if key == "add_provider":
        proto = str(data.get("custom_protocol") or DEFAULT_LLM_PROTOCOL)
        await _handle_add_provider_input(
            message, state, session_factory, llm_repository, protocol=proto, locale=locale
        )
        return
    if key in _EDIT_PROVIDER_KEYS and data.get("provider_id"):
        await _handle_edit_provider_input(
            message, state, session_factory, llm_repository, key, int(data["provider_id"]), locale=locale
        )
        return
    if key == "add_model" and data.get("provider_id"):
        await _handle_add_model_input(
            message,
            state,
            session_factory,
            llm_repository,
            int(data["provider_id"]),
            auto_test=bool(data.get("auto_test_model")),
            locale=locale,
        )
        return
    if key in _EDIT_MODEL_KEYS and data.get("model_id"):
        await _handle_edit_model_input(
            message, state, session_factory, llm_repository, key, int(data["model_id"]), locale=locale
        )
