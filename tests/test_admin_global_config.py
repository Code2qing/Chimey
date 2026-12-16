"""超管控制台「⚙️ 全局配置」面板及群组「📣 主动讨论中心」平铺 10 项参数测试。"""

from unittest.mock import AsyncMock, MagicMock

import pytest
from cryptography.fernet import Fernet

from src.bot.handlers.admin.global_config import (
    cb_gcfg_category,
    cb_gcfg_cycle,
    cb_gcfg_edit_start,
    cb_gcfg_reset,
    cb_gcfg_root,
    cb_gcfg_toggle,
    handle_gcfg_value_input,
)
from src.bot.handlers.admin.global_config_keyboards import (
    _build_gcfg_category_keyboard,
    _build_gcfg_edit_keyboard,
    _build_gcfg_root_keyboard,
)
from src.bot.handlers.admin.group_keyboards import (
    _build_proactive_center_keyboard,
    _render_proactive_center_text,
)
from src.bot.handlers.admin.keyboards import _build_root_keyboard
from src.bot.handlers.admin.proactive import handle_config_value_input
from src.bot.states import AdminGlobalConfigInputState, AdminPanelInputState
from src.config import settings
from src.db.models import Chat
from src.services.global_config import GlobalConfigStore
from src.services.global_config_schema import GLOBAL_CONFIG_CATEGORIES, GLOBAL_CONFIG_SPECS
from tests.conftest import FakeSessionFactory


def _make_callback(data: str) -> MagicMock:
    cb = MagicMock()
    cb.data = data
    cb.from_user = MagicMock(id=123)
    cb.message = MagicMock()
    cb.message.edit_text = AsyncMock()
    cb.message.chat = MagicMock(id=123)
    cb.answer = AsyncMock()
    cb.bot = AsyncMock()
    return cb


def _make_fsm() -> MagicMock:
    store: dict[str, object] = {}
    state_box = {"state": None}
    fsm = MagicMock()
    fsm.clear = AsyncMock(side_effect=lambda: (store.clear(), state_box.update(state=None)))
    fsm.set_state = AsyncMock(side_effect=lambda s: state_box.update(state=s))
    fsm.get_state = AsyncMock(side_effect=lambda: state_box["state"])
    fsm.update_data = AsyncMock(side_effect=lambda **kw: store.update(kw))
    fsm.get_data = AsyncMock(side_effect=lambda: dict(store))
    return fsm


def _all_buttons(markup) -> list:
    return [btn for row in markup.inline_keyboard for btn in row]


def test_root_keyboard_and_callback_data_length_budget():
    """验证控制台首页包含全局配置入口，且全部 35 项按钮 callback_data 均严格 <= 64 字节。"""
    root_btns = _all_buttons(_build_root_keyboard())
    assert any(b.callback_data == "adm:gcfg" for b in root_btns)

    store = GlobalConfigStore(repo=AsyncMock())
    for b in _all_buttons(_build_gcfg_root_keyboard()):
        assert len(b.callback_data.encode("utf-8")) <= 64

    for cat in GLOBAL_CONFIG_CATEGORIES:
        kb = _build_gcfg_category_keyboard(cat, store)
        for b in _all_buttons(kb):
            assert len(b.callback_data.encode("utf-8")) <= 64

    for spec in GLOBAL_CONFIG_SPECS.values():
        store.override_for_test(**{spec.key: spec.default})
        kb = _build_gcfg_edit_keyboard(spec, store)
        for b in _all_buttons(kb):
            assert len(b.callback_data.encode("utf-8")) <= 64


@pytest.mark.asyncio
async def test_global_config_panel_toggle_cycle_edit_secret_and_reset(monkeypatch):
    """覆盖全局配置面板的首页、分类、开关切换、枚举循环、敏感 Key 撤回加密与恢复默认。"""
    monkeypatch.setattr(settings, "LLM_CONFIG_ENCRYPTION_KEY", Fernet.generate_key().decode())
    mock_repo = AsyncMock()
    store = GlobalConfigStore(repo=mock_repo)
    sf = FakeSessionFactory()
    fsm = _make_fsm()

    # 1. 进入全局配置首页与网络搜索分类
    cb_root = _make_callback("adm:gcfg")
    await cb_gcfg_root(cb_root, fsm, config_store=store)
    assert "全局配置中心" in cb_root.message.edit_text.await_args.args[0]

    cb_cat = _make_callback("adm:gc:c:web_search")
    await cb_gcfg_category(cb_cat, fsm, config_store=store)
    assert "网络搜索" in cb_cat.message.edit_text.await_args.args[0]

    # 2. 一键切换 bool 开关（网络搜索默认 True -> 切换为 False）与循环 choice
    assert store.get().web_search_enabled is True
    cb_toggle = _make_callback("adm:gc:t:web_search_enabled")
    await cb_gcfg_toggle(cb_toggle, fsm, sf, config_store=store)
    assert store.get().web_search_enabled is False

    cb_cycle = _make_callback("adm:gc:y:web_search_provider")
    await cb_gcfg_cycle(cb_cycle, fsm, sf, config_store=store)
    assert store.get().web_search_provider == "tavily"

    # 3. 编辑敏感 Key：自动撤回原消息、脱敏反馈、内存更新
    cb_edit = _make_callback("adm:gc:e:embedding_api_key")
    await cb_gcfg_edit_start(cb_edit, fsm, config_store=store)
    assert await fsm.get_state() == AdminGlobalConfigInputState.waiting_value

    msg_secret = MagicMock()
    msg_secret.text = "sk-super-secret-123456"
    msg_secret.message_id = 55
    msg_secret.chat = MagicMock(id=123)
    msg_secret.bot = AsyncMock()
    msg_secret.bot.send_message = AsyncMock()
    msg_secret.delete = AsyncMock()

    await handle_gcfg_value_input(msg_secret, fsm, sf, config_store=store)
    msg_secret.delete.assert_awaited_once()
    assert store.get().embedding_api_key == "sk-super-secret-123456"
    assert await fsm.get_state() is None
    # 反馈消息不泄漏明文 Key
    sent_texts = [call.kwargs["text"] for call in msg_secret.bot.send_message.await_args_list]
    assert all("sk-super-secret-123456" not in t for t in sent_texts)

    # 4. 非法输入留在 FSM 状态不清空
    cb_edit_num = _make_callback("adm:gc:e:llm_max_iterations")
    await cb_gcfg_edit_start(cb_edit_num, fsm, config_store=store)
    msg_bad = MagicMock()
    msg_bad.text = "0"
    msg_bad.message_id = 56
    msg_bad.chat = MagicMock(id=123)
    msg_bad.bot = AsyncMock()
    msg_bad.bot.send_message = AsyncMock()
    await handle_gcfg_value_input(msg_bad, fsm, sf, config_store=store)
    assert await fsm.get_state() == AdminGlobalConfigInputState.waiting_value

    # 5. 一键恢复默认（网络搜索默认 True）
    cb_reset = _make_callback("adm:gc:r:web_search_enabled")
    await cb_gcfg_reset(cb_reset, fsm, sf, config_store=store)
    assert store.get().web_search_enabled is True
    mock_repo.delete_key.assert_awaited_once()


@pytest.mark.asyncio
async def test_proactive_center_flat_10_params_and_input_validation(fake_redis):
    """验证群组主动讨论中心 10 项参数两列 5 行平铺排布及新参数输入校验与 Redis 缓存失效。"""
    chat = Chat(
        chat_id=-10088,
        title="Flat Test Chat",
        is_active=True,
        proactive_enabled=True,
        proactive_mode="all",
        proactive_cooldown_utility=1800,
        proactive_cooldown_banter=7200,
        proactive_min_message_gap=20,
        proactive_max_daily_banter=3,
        proactive_velocity_window_seconds=180,
        proactive_velocity_msg_threshold=6,
        proactive_velocity_user_threshold=2,
        proactive_utility_delay_seconds=45.0,
        proactive_banter_delay_seconds=8.5,
        proactive_quiet_hours="01:00-08:00",
        proactive_negative_feedback_count=0,
        timezone="Asia/Shanghai",
    )

    text = _render_proactive_center_text(
        chat,
        runtime_stats={
            "is_penalty": False,
            "in_cd_u": False,
            "remain_u": 0,
            "in_cd_b": False,
            "remain_b": 0,
            "msg_counter": 5,
            "v_msgs": 4,
            "v_users": 2,
            "velocity_window": 180,
        },
    )
    assert "窗口 <code>180s</code>" in text
    assert "实用 <code>45s</code>" in text
    assert "闲聊 <code>8.5s</code>" in text
    assert "近 3 分钟热度" in text

    kb = _build_proactive_center_keyboard(chat, is_penalty=False)
    # 排布结构：1 行开关刷新 + 1 行模式选择 + 5 行参数(10个两列) + 1 行返回 = 8 行
    assert len(kb.inline_keyboard) == 8
    param_rows = kb.inline_keyboard[2:7]
    assert all(len(row) == 2 for row in param_rows)
    param_cbs = {btn.callback_data for row in param_rows for btn in row}
    expected_keys = {
        "cooldown_utility",
        "cooldown_banter",
        "min_message_gap",
        "max_daily_banter",
        "velocity_window",
        "velocity_msgs",
        "velocity_users",
        "utility_delay",
        "banter_delay",
        "quiet_hours",
    }
    assert param_cbs == {f"adm:cfg:-10088:{k}" for k in expected_keys}

    # 验证热度窗口下界 (< 10 拦截) 与合法浮点延迟保存并失效 Redis 缓存
    await fake_redis.set("tg:chat:-10088:proactive_cfg", '{"stale": true}')
    fsm = _make_fsm()
    await fsm.set_state(AdminPanelInputState.waiting_config_value)
    await fsm.update_data(panel_chat_id=-10088, config_key="velocity_window", config_scope="proactive")

    repo = AsyncMock()
    repo.get_chat.return_value = chat
    sf = FakeSessionFactory()

    msg_bad = MagicMock(text="5", message_id=10, chat=MagicMock(id=123), bot=AsyncMock())
    msg_bad.bot.send_message = AsyncMock()
    await handle_config_value_input(msg_bad, fsm, sf, chat_repo=repo, redis_client=fake_redis)
    assert await fsm.get_state() == AdminPanelInputState.waiting_config_value
    repo.update_proactive_config.assert_not_awaited()

    await fsm.update_data(panel_chat_id=-10088, config_key="banter_delay", config_scope="proactive")
    msg_ok = MagicMock(text="12.5", message_id=11, chat=MagicMock(id=123), bot=AsyncMock())
    msg_ok.bot.send_message = AsyncMock()
    await handle_config_value_input(msg_ok, fsm, sf, chat_repo=repo, redis_client=fake_redis)
    assert await fsm.get_state() is None
    repo.update_proactive_config.assert_awaited_once()
    assert repo.update_proactive_config.await_args.kwargs["proactive_banter_delay_seconds"] == 12.5
    assert await fake_redis.get("tg:chat:-10088:proactive_cfg") is None


@pytest.mark.asyncio
async def test_global_config_clear_secret_without_encryption_key_and_proactive_upper_bounds(
    monkeypatch, fake_redis
):
    """未配加密密钥时仍允许发 '-' 清空敏感项；按群配置拦截超大上界且免打扰支持 '-' 清空。"""
    monkeypatch.setattr(settings, "LLM_CONFIG_ENCRYPTION_KEY", None)
    mock_repo = AsyncMock()
    store = GlobalConfigStore(repo=mock_repo)
    sf = FakeSessionFactory()
    fsm = _make_fsm()

    cb_edit = _make_callback("adm:gc:e:tavily_api_key")
    await cb_gcfg_edit_start(cb_edit, fsm, config_store=store)
    msg_clear = MagicMock(text="-", message_id=90, chat=MagicMock(id=123), bot=AsyncMock())
    msg_clear.bot.send_message = AsyncMock()
    msg_clear.delete = AsyncMock()
    await handle_gcfg_value_input(msg_clear, fsm, sf, config_store=store)
    assert store.get().tavily_api_key is None
    assert await fsm.get_state() is None

    # 群主动配置上界拦截与 quiet_hours 支持 '-' 清空
    repo = AsyncMock()
    repo.get_chat.return_value = Chat(chat_id=-10089, title="Bound Chat")
    await fsm.set_state(AdminPanelInputState.waiting_config_value)
    await fsm.update_data(panel_chat_id=-10089, config_key="velocity_window", config_scope="proactive")
    msg_over = MagicMock(text="999999", message_id=91, chat=MagicMock(id=123), bot=AsyncMock())
    msg_over.bot.send_message = AsyncMock()
    await handle_config_value_input(msg_over, fsm, sf, chat_repo=repo, redis_client=fake_redis)
    assert await fsm.get_state() == AdminPanelInputState.waiting_config_value
    repo.update_proactive_config.assert_not_awaited()

    await fsm.update_data(panel_chat_id=-10089, config_key="quiet_hours", config_scope="proactive")
    msg_dash = MagicMock(text="-", message_id=92, chat=MagicMock(id=123), bot=AsyncMock())
    msg_dash.bot.send_message = AsyncMock()
    await handle_config_value_input(msg_dash, fsm, sf, chat_repo=repo, redis_client=fake_redis)
    assert await fsm.get_state() is None
    repo.update_proactive_config.assert_awaited_once_with(
        sf.write_sessions[-1], chat_id=-10089, proactive_quiet_hours=None
    )


@pytest.mark.asyncio
async def test_usage_footer_mode_auto_on_off():
    """验证回复消耗提示策略：auto 有单价时显示、0 单价隐藏；on 始终显示；off 始终隐藏。"""
    from types import SimpleNamespace

    from src.bot.handlers.chat_helpers import settle_usage_and_append_footer
    from src.services.global_config import global_config_store

    sf = FakeSessionFactory()
    l_repo = AsyncMock()
    l_repo.get_daily_quota_used.return_value = 5.0
    zero_reply = SimpleNamespace(usage_records=[], total_credits=0.0, total_tokens=120)
    paid_reply = SimpleNamespace(usage_records=[], total_credits=2.5, total_tokens=800)

    # 默认 auto：0 单价隐藏，有单价显示
    global_config_store.override_for_test(usage_footer_mode="auto")
    out_zero = await settle_usage_and_append_footer(
        sf, l_repo, -1001, 1, 10, "Asia/Shanghai", 1000.0, zero_reply, "干净回复"
    )
    assert out_zero == "干净回复"
    out_paid = await settle_usage_and_append_footer(
        sf, l_repo, -1001, 1, 11, "Asia/Shanghai", 1000.0, paid_reply, "计费回复"
    )
    assert "本次消耗 `2.50` Credits" in out_paid

    # on：0 单价也显示
    global_config_store.override_for_test(usage_footer_mode="on")
    out_on = await settle_usage_and_append_footer(
        sf, l_repo, -1001, 1, 12, "Asia/Shanghai", 1000.0, zero_reply, "强制展示"
    )
    assert "本次消耗 `0.00` Credits" in out_on

    # off：有单价也隐藏
    global_config_store.override_for_test(usage_footer_mode="off")
    out_off = await settle_usage_and_append_footer(
        sf, l_repo, -1001, 1, 13, "Asia/Shanghai", 1000.0, paid_reply, "静默计费"
    )
    assert out_off == "静默计费"


@pytest.mark.asyncio
async def test_root_cold_start_hints_and_model_quick_bind_button():
    """验证控制台首页冷启动提醒，以及导入首个模型时全局主模型为空出现一键绑定按钮。"""
    from types import SimpleNamespace

    from src.bot.handlers.admin.keyboards import _render_root_text
    from src.bot.handlers.admin.provider_presets import cb_provider_pick_remote_model

    root_no_model = _render_root_text(1, 0, 1, has_main_model=False)
    assert "尚未配置默认主模型" in root_no_model
    assert "/activate" in root_no_model

    root_ready = _render_root_text(1, 1, 1, has_main_model=True)
    assert "尚未配置默认主模型" not in root_ready

    fsm = _make_fsm()
    await fsm.update_data(
        remote_models_provider_id=7,
        remote_models_cache=[{"id": "gpt-4.1", "display_name": "GPT-4.1"}],
    )
    l_repo = AsyncMock()
    l_repo.create_model.return_value = SimpleNamespace(id=42)
    l_repo.get_provider.return_value = SimpleNamespace(name="OpenAI", models=[])
    l_repo.get_binding.return_value = None

    cb = _make_callback("adm:provmdlpick:7:0:0")
    await cb_provider_pick_remote_model(cb, fsm, FakeSessionFactory(), llm_repository=l_repo)
    sent_text = cb.message.edit_text.await_args.args[0]
    sent_kb = cb.message.edit_text.await_args.kwargs["reply_markup"]
    assert "尚未绑定全局默认主模型" in sent_text
    assert any(b.callback_data == "adm:llmbind:0:main:42" for b in _all_buttons(sent_kb))


@pytest.mark.asyncio
async def test_retrieval_wizard_and_test_prompt_enable_switch(monkeypatch):
    """验证 Embedding 接入向导完成与测试通过后，若总开关关闭则醒目提示并展示一键开启按钮。"""
    from unittest.mock import patch

    from src.bot.handlers.admin.retrieval_wizard import (
        cb_retrieval_test_connection,
        handle_retrieval_wizard_input,
    )
    from src.bot.states import AdminRetrievalWizardState

    monkeypatch.setattr(settings, "LLM_CONFIG_ENCRYPTION_KEY", Fernet.generate_key().decode())
    store = GlobalConfigStore(repo=AsyncMock())
    sf = FakeSessionFactory()
    fsm = _make_fsm()
    await fsm.set_state(AdminRetrievalWizardState.waiting_credentials)
    await fsm.update_data(wizard_kind="embed", wizard_tpl_id="siliconflow")

    msg = MagicMock(text="sk-embed-123", message_id=70, chat=MagicMock(id=123), bot=AsyncMock())
    msg.bot.send_message = AsyncMock()
    msg.delete = AsyncMock()
    await handle_retrieval_wizard_input(msg, fsm, sf, config_store=store)

    saved_call = msg.bot.send_message.await_args
    assert "总开关仍为关闭状态" in saved_call.kwargs["text"]
    assert any(
        b.callback_data == "adm:gc:t:embedding_enabled" and "一键开启" in b.text
        for b in _all_buttons(saved_call.kwargs["reply_markup"])
    )

    cb_test = _make_callback("adm:ret:test:embed")
    with patch(
        "src.bot.handlers.admin.retrieval_wizard.EmbeddingService.test_connection",
        new=AsyncMock(return_value=(1024, 0.25)),
    ):
        await cb_retrieval_test_connection(cb_test, fsm, sf, config_store=store)
    test_text = cb_test.message.edit_text.await_args.args[0]
    assert "Embedding 总开关当前尚未开启" in test_text

    # 开启总开关后，一键开启快捷按钮自动消失
    await store.toggle_bool(sf, "embedding_enabled")
    kb_after = _build_gcfg_category_keyboard("retrieval", store)
    assert not any("一键开启 Embedding" in b.text for b in _all_buttons(kb_after))
