"""覆盖本次四项核心改动的端到端单元测试：
1. Agent 最大迭代轮数默认 8 + 按群自定义（问答流控面板 + 群聊/代理/主动 3 条运行路径）
2. Embedding & Rerank 模型/Base URL/Query 指令默认均为空 + 未配置快速降级与跳过切片
3. 超管控制台首页收拢与全局配置中心层级重构（视觉参数归属模型中心、TTS 超时并入 TTS 中心）
"""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.bot.handlers.admin.flowctl import cb_flowctl_input, cb_flowctl_menu, cb_flowctl_reset
from src.bot.handlers.admin.global_config import (
    cb_gcfg_category,
    cb_gcfg_edit_start,
    cb_gcfg_reset,
    handle_gcfg_value_input,
)
from src.bot.handlers.admin.global_config_keyboards import (
    _build_gcfg_category_keyboard,
    _build_gcfg_edit_keyboard,
    _build_gcfg_root_keyboard,
)
from src.bot.handlers.admin.group_keyboards import _build_flowctl_keyboard, _render_flowctl_text
from src.bot.handlers.admin.keyboards import _build_root_keyboard
from src.bot.handlers.admin.llm_keyboards import _build_llmhub_keyboard, _render_llmhub_text
from src.bot.handlers.admin.proactive import handle_config_value_input
from src.bot.handlers.admin.proxy import handle_proxy_chat_message
from src.bot.handlers.admin.tts_keyboards import _build_ttshub_keyboard, _render_ttshub_text
from src.bot.handlers.chat import _run_agent_chat_turn
from src.bot.handlers.chat_helpers import load_chat_agent_context
from src.bot.states import AdminGlobalConfigInputState, AdminPanelInputState
from src.db.models import Chat
from src.services.agent import AgentService
from src.services.embedding import EmbeddingNotConfiguredError, EmbeddingService
from src.services.global_config import GlobalConfigStore, global_config_store
from src.services.global_config_schema import (
    GLOBAL_CONFIG_CATEGORIES,
    GLOBAL_CONFIG_SPECS,
    GlobalConfigSnapshot,
    parse_and_validate_config_input,
)
from src.services.llm_types import ResolvedLLMConfig
from src.services.rerank import execute_rerank_request
from src.services.search import HybridSearchService
from src.workers.embedding_worker import EmbeddingWorker
from src.workers.proactive_prompts import PreparedChatConfig, ProactiveTaskMeta
from src.workers.proactive_worker import ProactiveWorker
from tests.conftest import FakeSessionFactory


def _all_buttons(markup) -> list:
    return [btn for row in markup.inline_keyboard for btn in row]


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


def test_defaults_for_iterations_embedding_and_rerank():
    """验证 Agent 迭代默认 8，Embedding/Rerank 模型、Base URL、Query 指令默认均为空且可 '-' 清空。"""
    snap = GlobalConfigSnapshot()
    assert snap.llm_max_iterations == 8
    assert snap.embedding_model is None
    assert snap.embedding_api_base is None
    assert snap.embedding_query_instruction == ""
    assert snap.rerank_model is None
    assert snap.rerank_api_base is None

    for key in ("embedding_model", "embedding_api_base", "rerank_model", "rerank_api_base"):
        assert parse_and_validate_config_input(GLOBAL_CONFIG_SPECS[key], "-") is None


@pytest.mark.asyncio
async def test_unconfigured_embedding_and_rerank_guard_and_chunker_skip():
    """未配置或关闭 Embedding/Rerank 时快速失败或静默降级，不发外部请求且 EmbeddingWorker 跳过补全。"""
    emb = EmbeddingService()
    assert emb.is_configured is False
    assert emb.is_enabled is False
    assert emb.model == ""
    assert emb.api_base == ""

    mock_http_client = AsyncMock()
    with (
        patch("src.services.embedding.get_shared_http_client", return_value=mock_http_client),
        pytest.raises(EmbeddingNotConfiguredError),
    ):
        await emb.get_embedding("hello world")
    mock_http_client.post.assert_not_awaited()

    # 仅配模型未配 Base 仍视为未配置
    global_config_store.override_for_test(embedding_model="@cf/qwen/qwen3-embedding-0.6b")
    assert emb.is_configured is False

    # 混合检索跳过 Embedding 降级 BM25；Rerank 即使开启但缺 Base/Model 也平滑降级 RRF
    global_config_store.override_for_test(rerank_enabled=True, rerank_api_key="sk-rk")
    search = HybridSearchService(embedding_service=emb, chunk_repo=AsyncMock())
    vec, elapsed = await search.compute_query_embedding("测试查询")
    assert vec is None and elapsed == 0.0

    candidates = [
        {"id": 1, "raw_content": "a"},
        {"id": 2, "raw_content": "b"},
    ]
    with patch("src.services.rerank.get_shared_http_client", return_value=mock_http_client):
        res = await search.finalize_rerank(chat_id=-100, query="q", candidates=candidates, final_limit=1)
        direct = await execute_rerank_request(None, "sk-rk", "@cf/baai/bge-reranker-base", "q", candidates, top_n=1)
    assert res == [candidates[0]]
    assert direct == [candidates[0]]
    mock_http_client.post.assert_not_awaited()

    # EmbeddingWorker 在未开启或未配置时直接跳过，不查库也不调用上游
    chunk_repo = AsyncMock()
    embedder = EmbeddingWorker(
        session_factory=FakeSessionFactory(),
        embedding_service=emb,
        chunk_repo=chunk_repo,
    )
    assert await embedder.run_once() == 0
    chunk_repo.get_unembedded_chunks.assert_not_awaited()

    # 配齐模型与 Base 后恢复 is_configured，开启总开关后恢复 is_active
    global_config_store.override_for_test(
        embedding_api_base="https://api.cloudflare.com/client/v4/accounts/acc/ai/v1"
    )
    assert emb.is_configured is True
    assert emb.is_active is False
    global_config_store.override_for_test(embedding_enabled=True)
    assert emb.is_active is True


@pytest.mark.asyncio
async def test_agent_service_per_call_max_iterations_override():
    """AgentService.chat 的 max_iterations 参数仅覆盖当次调用，不影响全局默认值 8。"""
    agent = AgentService()
    assert agent.max_iterations == 8

    tool_call = MagicMock()
    tool_call.id = "tc_1"
    tool_call.function.name = "get_recent_messages"
    tool_call.function.arguments = "{}"

    tool_msg = MagicMock()
    tool_msg.tool_calls = [tool_call]
    tool_msg.content = ""
    tool_msg.to_dict.return_value = {"role": "assistant", "content": "", "tool_calls": []}

    summary_msg = MagicMock()
    summary_msg.tool_calls = None
    summary_msg.content = "收尾总结"
    summary_msg.to_dict.return_value = {"role": "assistant", "content": "收尾总结"}

    def _resp(msg):
        r = MagicMock()
        r.choices = [MagicMock(message=msg, finish_reason="stop")]
        r.usage = None
        return r

    # 2 轮工具调用 + 1 次最终总结 = 3 次 completion
    completion_mock = AsyncMock(side_effect=[_resp(tool_msg), _resp(tool_msg), _resp(summary_msg)])
    llm_cfg = ResolvedLLMConfig(model="openai/gpt-4o-mini", api_key="k", api_base="https://api.test/v1")

    with (
        patch("src.services.agent.llm_complete", completion_mock),
        patch("src.services.agent.dispatch_tool_call", new=AsyncMock(return_value={"ok": True})),
    ):
        reply = await agent.chat(
            session_factory=FakeSessionFactory(),
            chat_id=-1001,
            chat_title="群A",
            timezone_str="Asia/Shanghai",
            user_query="查一下",
            recent_context=[],
            llm_config=llm_cfg,
            max_iterations=2,
        )

    assert str(reply) == "收尾总结"
    assert completion_mock.await_count == 3
    assert agent.max_iterations == 8


@pytest.mark.asyncio
async def test_per_group_max_iterations_propagated_across_chat_proxy_and_proactive():
    """群聊问答、超管代理对话、主动讨论回复 3 条链路均透传按群 agent_max_iterations。"""
    chat_rec = Chat(
        chat_id=-10099,
        title="定制轮数群",
        is_active=True,
        proactive_enabled=True,
        proactive_mode="all",
        timezone="Asia/Shanghai",
        agent_max_iterations=12,
    )
    chat_repo = AsyncMock()
    chat_repo.get_chat.return_value = chat_rec
    llm_cfg = ResolvedLLMConfig(model="openai/gpt-4o-mini", api_key="k", api_base="https://api.test/v1")

    # 1. 群聊正常问答路径
    with (
        patch("src.bot.handlers.chat_helpers.resolve_chat_llm_config", new=AsyncMock(return_value=llm_cfg)),
        patch("src.bot.handlers.chat_helpers.resolve_chat_tts_config", new=AsyncMock(return_value=None)),
        patch("src.bot.handlers.chat_helpers.memory_service.build_working_memory", new=AsyncMock(return_value=[])),
    ):
        ctx, err = await load_chat_agent_context(
            FakeSessionFactory(), chat_repo, -10099, 10, None, bot_id=1
        )
    assert err is None and ctx is not None
    assert ctx.max_iterations == 12

    msg = MagicMock()
    msg.chat.id = -10099
    msg.chat.title = "定制轮数群"
    msg.from_user = MagicMock(id=5, full_name="Alice", username="alice")
    msg.message_id = 10
    with patch("src.bot.handlers.chat.agent_service.chat", new=AsyncMock(return_value="ok")) as chat_mock:
        await _run_agent_chat_turn(FakeSessionFactory(), AsyncMock(), AsyncMock(), msg, ctx, "hi", None, "Bot", None)
    assert chat_mock.await_args.kwargs["max_iterations"] == 12

    # 2. 超管私聊代理对话路径
    proxy_msg = MagicMock()
    proxy_msg.chat.id = 123
    proxy_msg.from_user = MagicMock(id=123, full_name="Admin", username="admin")
    proxy_msg.message_id = 20
    proxy_msg.text = "帮我查"
    proxy_msg.caption = None
    proxy_msg.photo = None
    proxy_msg.reply_to_message = None
    proxy_msg.bot = AsyncMock()
    proxy_msg.bot.me = AsyncMock(return_value=MagicMock(full_name="Bot", username="bot"))
    fsm = _make_fsm()
    await fsm.update_data(target_chat_id=-10099, target_chat_title="定制轮数群", timezone="Asia/Shanghai")

    with (
        patch("src.bot.handlers.admin.proxy.resolve_chat_llm_config", new=AsyncMock(return_value=llm_cfg)),
        patch("src.bot.handlers.admin.proxy.resolve_chat_tts_config", new=AsyncMock(return_value=None)),
        patch("src.bot.handlers.admin.proxy.memory_service.build_working_memory", new=AsyncMock(return_value=[])),
        patch("src.bot.handlers.admin.proxy.agent_service.chat", new=AsyncMock(return_value="proxy ok")) as proxy_mock,
        patch("src.bot.handlers.admin.proxy._send_proxy_success_reply", new=AsyncMock()),
    ):
        await handle_proxy_chat_message(proxy_msg, fsm, FakeSessionFactory(), chat_repo=chat_repo)
    assert proxy_mock.await_args.kwargs["max_iterations"] == 12

    # 3. 主动讨论回复路径
    worker = ProactiveWorker(session_factory=FakeSessionFactory(), redis_client=AsyncMock(), chat_repo=chat_repo)
    parsed = ProactiveTaskMeta(
        chat_id=-10099,
        message_id=30,
        user_id=7,
        speaker="Bob",
        text="请问怎么配置",
        track="utility",
        sub_type="utility",
        reply_to_parent_id=None,
        trigger_dt=datetime.now(UTC),
    )
    cfg = PreparedChatConfig(
        chat_title="Telegram Group",
        timezone_str="Asia/Shanghai",
        custom_system_prompt=None,
        cooldown_sec=1800,
        min_msg_gap=20,
        max_daily_banter=3,
        chat_bot_id=None,
    )
    with (
        patch.object(worker, "_check_if_already_answered", new=AsyncMock(return_value=False)),
        patch("src.workers.proactive_worker.memory_service.build_working_memory", new=AsyncMock(return_value=[])),
        patch("src.workers.proactive_worker.resolve_chat_llm_config", new=AsyncMock(return_value=llm_cfg)),
        patch("src.workers.proactive_worker.resolve_chat_tts_config", new=AsyncMock(return_value=None)),
    ):
        loaded = await worker._load_execution_context(parsed, cfg, bot_id=1)
    assert loaded is not None
    assert cfg.agent_max_iterations == 12

    prompts = SimpleNamespace(custom_system_prompt=None, user_prompt="请回答", scene_instruction=None)
    with patch("src.workers.proactive_worker.agent_service.chat", new=AsyncMock(return_value="pro ok")) as pro_mock:
        await worker._generate_reply(parsed, cfg, [], llm_cfg, "Bot", prompts, "utility")
    assert pro_mock.await_args.kwargs["max_iterations"] == 12


@pytest.mark.asyncio
async def test_group_flowctl_max_iterations_ui_input_and_reset():
    """验证群组「🚦 问答流控」2×3 网格展示、输入校验、'-' 清空与一键恢复跟随全局。"""
    chat = Chat(
        chat_id=-10055,
        title="流控测试群",
        is_active=True,
        agent_max_concurrency=2,
        agent_daily_limit=1000.0,
        agent_daily_question_limit=200,
        agent_user_rate_limit_count=5,
        agent_user_rate_limit_window=600,
        agent_max_iterations=None,
    )
    text_default = _render_flowctl_text(chat)
    assert "跟随全局 (8 轮)" in text_default
    kb_default = _build_flowctl_keyboard(chat, -10055)
    # 6 项流控参数排 3 行（每行 2 列）+ 1 行返回 = 4 行
    assert len(kb_default.inline_keyboard) == 4
    assert all(len(row) == 2 for row in kb_default.inline_keyboard[:3])
    assert any("单次最多工具轮数：全局(8)" in b.text for b in _all_buttons(kb_default))

    repo = AsyncMock()
    repo.get_chat.return_value = chat
    sf = FakeSessionFactory()
    fsm = _make_fsm()

    # 打开流控菜单与编辑入口
    await cb_flowctl_menu(_make_callback("adm:flowmenu:-10055"), fsm, sf, chat_repo=repo)
    cb_in = _make_callback("adm:flow:-10055:max_iterations")
    await cb_flowctl_input(cb_in, fsm, sf, chat_repo=repo)
    assert await fsm.get_state() == AdminPanelInputState.waiting_config_value

    # 非法越界值（25）被拦截，保留输入状态
    msg_bad = MagicMock(text="25", message_id=1, chat=MagicMock(id=123), bot=AsyncMock())
    msg_bad.bot.send_message = AsyncMock()
    await handle_config_value_input(msg_bad, fsm, sf, chat_repo=repo)
    assert await fsm.get_state() == AdminPanelInputState.waiting_config_value
    repo.update_agent_flow_control.assert_not_awaited()

    # 合法值 12 落库
    msg_ok = MagicMock(text="12", message_id=2, chat=MagicMock(id=123), bot=AsyncMock())
    msg_ok.bot.send_message = AsyncMock()
    await handle_config_value_input(msg_ok, fsm, sf, chat_repo=repo)
    assert await fsm.get_state() is None
    repo.update_agent_flow_control.assert_awaited_once()
    assert repo.update_agent_flow_control.await_args.kwargs["agent_max_iterations"] == 12

    # 群已覆写时：文案显示群覆写，编辑页提供一键恢复按钮，点击恢复为 None
    chat.agent_max_iterations = 12
    assert "12 轮（群覆写）" in _render_flowctl_text(chat)
    cb_in2 = _make_callback("adm:flow:-10055:max_iterations")
    await cb_flowctl_input(cb_in2, fsm, sf, chat_repo=repo)
    edit_cbs = [b.callback_data for b in _all_buttons(cb_in2.message.edit_text.await_args.kwargs["reply_markup"])]
    assert "adm:flowreset:-10055:max_iterations" in edit_cbs

    repo.update_agent_flow_control.reset_mock()
    chat.agent_max_iterations = None
    cb_rst = _make_callback("adm:flowreset:-10055:max_iterations")
    await cb_flowctl_reset(cb_rst, fsm, sf, chat_repo=repo)
    assert repo.update_agent_flow_control.await_args.kwargs["agent_max_iterations"] is None

    # 文本发送 '-' 也可清除回跟随全局
    await fsm.set_state(AdminPanelInputState.waiting_config_value)
    await fsm.update_data(panel_chat_id=-10055, config_key="max_iterations", config_scope="agent_flow")
    repo.update_agent_flow_control.reset_mock()
    msg_clr = MagicMock(text="-", message_id=3, chat=MagicMock(id=123), bot=AsyncMock())
    msg_clr.bot.send_message = AsyncMock()
    await handle_config_value_input(msg_clr, fsm, sf, chat_repo=repo)
    assert repo.update_agent_flow_control.await_args.kwargs["agent_max_iterations"] is None


@pytest.mark.asyncio
async def test_superadmin_panel_reorganization_hierarchy_and_navigation():
    """验证首页收拢、全局配置 7 入口、视觉参数归属模型中心、TTS 超时直连 TTS 中心。"""
    # 1. 首页保留精简两列入口（含 MCP 授权管理 + 底部语言快速切换，移除最外层模型与 TTS 重复入口）
    root_cbs = [b.callback_data for b in _all_buttons(_build_root_keyboard())]
    assert root_cbs == [
        "adm:groups",
        "adm:proxy",
        "adm:bots",
        "adm:personas:0",
        "adm:gcfg",
        "adm:mo:p:0",
        "adm:lang_toggle",
    ]

    # 2. 全局配置中心包含 7 个内聚入口 + 返回控制台，且彻底移除 media 分类
    assert "media" not in GLOBAL_CONFIG_CATEGORIES
    gcfg_cbs = [b.callback_data for b in _all_buttons(_build_gcfg_root_keyboard())]
    assert gcfg_cbs == [
        "adm:llmhub",
        "adm:gc:c:retrieval",
        "adm:ttshub",
        "adm:gc:c:web_search",
        "adm:gc:c:proactive",
        "adm:gc:c:user_memory",
        "adm:gc:c:general",
        "adm:gc:c:pipeline",
        "adm:root",
    ]

    # 3. 模型与供应商中心：包含 🖼️ 视觉参数子页入口，返回指向全局配置
    llm_text = _render_llmhub_text(None, [])
    assert "看图缩放参数" in llm_text
    llm_cbs = [b.callback_data for b in _all_buttons(_build_llmhub_keyboard(None, []))]
    assert "adm:gc:c:vision" in llm_cbs
    assert llm_cbs[-1] == "adm:gcfg"

    # 视觉参数子页包含 3 个视觉配置项，返回指向模型与供应商
    store = GlobalConfigStore(repo=AsyncMock())
    vis_cbs = [b.callback_data for b in _all_buttons(_build_gcfg_category_keyboard("vision", store))]
    assert vis_cbs == [
        "adm:gc:e:vision_max_dimension",
        "adm:gc:e:vision_jpeg_quality",
        "adm:gc:e:vision_timeout",
        "adm:llmhub",
    ]

    # 4. 语音与 TTS 中心：包含 ⏱️ 合成超时入口，返回指向全局配置
    tts_text = _render_ttshub_text(None, [])
    assert "合成请求超时" in tts_text
    tts_cbs = [b.callback_data for b in _all_buttons(_build_ttshub_keyboard(None, []))]
    assert "adm:gc:e:tts_timeout" in tts_cbs
    assert tts_cbs[-1] == "adm:gcfg"

    # 编辑、保存、恢复 tts_timeout 均直返 TTS 中心（adm:ttshub）
    tts_edit_cbs = [
        b.callback_data for b in _all_buttons(_build_gcfg_edit_keyboard(GLOBAL_CONFIG_SPECS["tts_timeout"], store))
    ]
    assert tts_edit_cbs[-1] == "adm:ttshub"

    fsm = _make_fsm()
    sf = FakeSessionFactory()
    await cb_gcfg_category(_make_callback("adm:gc:c:vision"), fsm, config_store=store)
    await cb_gcfg_edit_start(_make_callback("adm:gc:e:tts_timeout"), fsm, config_store=store)
    assert await fsm.get_state() == AdminGlobalConfigInputState.waiting_value

    msg_tts = MagicMock(text="40", message_id=88, chat=MagicMock(id=123), bot=AsyncMock())
    msg_tts.bot.send_message = AsyncMock()
    mock_tts_repo = AsyncMock()
    mock_tts_repo.get_chat_config.return_value = None
    mock_tts_repo.list_providers.return_value = []

    await handle_gcfg_value_input(
        msg_tts, fsm, sf, config_store=store, tts_repository=mock_tts_repo
    )
    assert store.get().tts_timeout == 40.0
    # 第二条发送的面板应是 TTS 管理中心且准确展示注入 store 的新值 40s（M3）
    saved_panel_call = msg_tts.bot.send_message.await_args_list[-1]
    assert "语音与 TTS 管理中心" in saved_panel_call.kwargs["text"]
    assert "40s" in saved_panel_call.kwargs["text"]
    saved_kb_texts = [b.text for b in _all_buttons(saved_panel_call.kwargs["reply_markup"])]
    assert any("40s" in t for t in saved_kb_texts)

    cb_rst = _make_callback("adm:gc:r:tts_timeout")
    await cb_gcfg_reset(
        cb_rst, fsm, sf, config_store=store, tts_repository=mock_tts_repo
    )
    assert store.get().tts_timeout == 25.0
    assert "语音与 TTS 管理中心" in cb_rst.message.edit_text.await_args.args[0]
    assert "25s" in cb_rst.message.edit_text.await_args.args[0]

    # adm:gc:c:tts 重定向至 TTS 中心，adm:gc:c:media 提示未知分类
    cb_tts_cat = _make_callback("adm:gc:c:tts")
    await cb_gcfg_category(
        cb_tts_cat, fsm, session_factory=sf, config_store=store, tts_repository=mock_tts_repo
    )
    assert "语音与 TTS 管理中心" in cb_tts_cat.message.edit_text.await_args.args[0]

    cb_tts_no_sf = _make_callback("adm:gc:c:tts")
    await cb_gcfg_category(cb_tts_no_sf, fsm, session_factory=None, config_store=store)
    cb_tts_no_sf.answer.assert_awaited_once()
    assert cb_tts_no_sf.answer.await_args.kwargs.get("show_alert") is True

    cb_media = _make_callback("adm:gc:c:media")
    await cb_gcfg_category(cb_media, fsm, session_factory=sf, config_store=store)
    assert cb_media.answer.await_args.kwargs.get("show_alert") is True

    # TTS 中心刷新失败时提供兜底返回按钮且仍正常 answer
    failing_repo = AsyncMock()
    failing_repo.get_chat_config.side_effect = RuntimeError("db error")
    cb_rst_fail = _make_callback("adm:gc:r:tts_timeout")
    await cb_gcfg_reset(
        cb_rst_fail, fsm, sf, config_store=store, tts_repository=failing_repo
    )
    cb_rst_fail.answer.assert_awaited_once()
    fb_cbs = [b.callback_data for b in _all_buttons(cb_rst_fail.message.edit_text.await_args.kwargs["reply_markup"])]
    assert fb_cbs == ["adm:ttshub"]


@pytest.mark.asyncio
async def test_review_m1_l5_optional_str_clear_and_default_load_consistency():
    """验证 M1/L5：set_value('-', '无') 统一归一化为 None 删键，且存量等于新默认值的行不误标 overridden。"""
    from src.db.models import SystemConfig

    fake_db: dict[str, SystemConfig] = {
        "llm_max_iterations": SystemConfig(key="llm_max_iterations", value="8", is_secret=False),
        "embedding_query_instruction": SystemConfig(
            key="embedding_query_instruction", value="", is_secret=False
        ),
        "embedding_model": SystemConfig(
            key="embedding_model", value="openai/@cf/qwen/qwen3-embedding-0.6b", is_secret=False
        ),
    }
    mock_repo = AsyncMock()
    mock_repo.get_all.side_effect = lambda _s: list(fake_db.values())
    mock_repo.upsert_value.side_effect = lambda _s, key, value, is_secret=False: fake_db.__setitem__(
        key, SystemConfig(key=key, value=value, is_secret=is_secret)
    )
    mock_repo.delete_key.side_effect = lambda _s, key: fake_db.pop(key, None) is not None

    store = GlobalConfigStore(repo=mock_repo)
    sf = FakeSessionFactory()

    # L5: 存量 DB 值与新默认值重合时不计入 overridden_keys
    snap = await store.load(sf)
    assert snap.llm_max_iterations == 8
    assert not store.is_overridden("llm_max_iterations")
    assert not store.is_overridden("embedding_query_instruction")
    assert store.is_overridden("embedding_model")

    # M1: 代码侧 set_value(..., '-') 应归一化为 None 并删除 DB 覆盖行，重启 load 后一致
    await store.set_value(sf, "embedding_model", "-")
    assert store.get().embedding_model is None
    assert "embedding_model" not in fake_db
    assert not store.is_overridden("embedding_model")

    reloaded = await store.load(sf)
    assert reloaded.embedding_model is None
    assert not store.is_overridden("embedding_model")


@pytest.mark.asyncio
async def test_review_m2_l1_embedding_hot_clear_mid_retry_chunker_state_and_rerank_whitespace(caplog):
    """验证 M2/L1：重试期间热清空快速失败、ChunkerWorker 告警状态机、Rerank 空白/半配置降级。"""
    import logging

    # 反向半配置（仅有 Base 无模型）也视为未配置
    global_config_store.override_for_test(
        embedding_model=None,
        embedding_api_base="https://api.example.com/v1",
    )
    emb = EmbeddingService(max_retries=3)
    assert emb.is_configured is False

    # M2: 第 1 次失败进入退避时热清空配置，第 2 次重试应立即抛出 EmbeddingNotConfiguredError 且不再发请求
    global_config_store.override_for_test(
        embedding_enabled=True,
        embedding_model="@cf/qwen/qwen3-embedding-0.6b",
        embedding_api_base="https://api.example.com/v1",
    )
    assert emb.is_configured is True

    async def _fail_once_then_clear(*args, **kwargs):
        global_config_store.override_for_test(embedding_api_base=None)
        raise RuntimeError("transient network error")

    mock_http_client = AsyncMock()
    mock_http_client.post.side_effect = _fail_once_then_clear
    with (
        patch("src.services.embedding.get_shared_http_client", return_value=mock_http_client),
        patch("src.services.embedding.asyncio.sleep", new=AsyncMock()),
        pytest.raises(EmbeddingNotConfiguredError),
    ):
        await emb.get_embedding("retry test")
    assert mock_http_client.post.await_count == 1

    # EmbeddingWorker 告警状态机：开关开启但未配齐仅首次告警 -> 静默 -> 配齐恢复 -> 再清空后重新告警一次
    chunk_repo = AsyncMock()
    chunk_repo.get_unembedded_chunks.return_value = []
    embedder = EmbeddingWorker(
        session_factory=FakeSessionFactory(),
        embedding_service=emb,
        chunk_repo=chunk_repo,
    )
    with caplog.at_level(logging.WARNING, logger="chimey.embedder"):
        assert await embedder.run_once() == 0
        assert await embedder.run_once() == 0
    warn_count_1 = sum("尚未填完模型或 API Base" in r.getMessage() for r in caplog.records)
    assert warn_count_1 == 1

    global_config_store.override_for_test(embedding_api_base="https://api.example.com/v1")
    assert await embedder.run_once() == 0
    chunk_repo.get_unembedded_chunks.assert_awaited_once()

    global_config_store.override_for_test(embedding_api_base=None)
    with caplog.at_level(logging.WARNING, logger="chimey.embedder"):
        assert await embedder.run_once() == 0
    warn_count_2 = sum("尚未填完模型或 API Base" in r.getMessage() for r in caplog.records)
    assert warn_count_2 == 2

    # L1: 纯空白 rerank_api_base / rerank_api_key / 缺 rerank_model 均安全降级不发 HTTP 请求
    cands = [{"id": 1, "raw_content": "a"}, {"id": 2, "raw_content": "b"}]
    svc_ws_base = HybridSearchService(
        embedding_service=AsyncMock(),
        rerank_enabled=True,
        rerank_api_base="   ",
        rerank_api_key="rk",
        rerank_model="m",
    )
    svc_ws_key = HybridSearchService(
        embedding_service=AsyncMock(),
        rerank_enabled=True,
        rerank_api_base="https://api.example.com/v1",
        rerank_api_key="   ",
        rerank_model="m",
    )
    svc_no_model = HybridSearchService(
        embedding_service=AsyncMock(),
        rerank_enabled=True,
        rerank_api_base="https://api.example.com/v1",
        rerank_api_key="rk",
        rerank_model="   ",
    )
    with patch("httpx.AsyncClient") as mock_http:
        assert await svc_ws_base.finalize_rerank(-1, "q", cands, 1) == [cands[0]]
        assert await svc_ws_key.finalize_rerank(-1, "q", cands, 1) == [cands[0]]
        assert await svc_no_model.finalize_rerank(-1, "q", cands, 1) == [cands[0]]
        assert await execute_rerank_request("https://api.example.com/v1", "   ", "m", "q", cands, 1) == [cands[0]]
    mock_http.assert_not_called()


@pytest.mark.asyncio
async def test_review_l2_l3_m4_agent_bounds_none_inheritance_vision_and_repo_clear():
    """验证 L2/L3/M4：AgentService 非法轮数回退、群级 None 继承与归零、流控边界、视觉子页保存与 DB 置 NULL。"""
    from sqlalchemy.dialects import postgresql

    from src.db.repositories.chat import ChatRepository
    from src.services.llm_config import LLMNotConfiguredError, resolve_chat_llm_config
    from src.workers.proactive_prompts import build_chat_config_if_eligible

    # L2: AgentService 直接拦截 0 / 负数 / 超上限 / bool，安全回退全局默认 8
    agent = AgentService()
    for bad in (0, -3, 21, True, False, None):
        assert agent._resolve_effective_max_iterations(bad) == 8
    assert agent._resolve_effective_max_iterations(1) == 1
    assert agent._resolve_effective_max_iterations(20) == 20

    # M4: 未配置默认主模型错误提示使用新菜单路径
    empty_repo = AsyncMock()
    empty_repo.get_llm_config.return_value = None
    with pytest.raises(LLMNotConfiguredError, match="⚙️ 全局配置 → 🌐 模型与供应商"):
        await resolve_chat_llm_config(AsyncMock(), -1001, repo=empty_repo)

    # build_chat_config_if_eligible 与 ProactiveWorker 归零覆盖
    chat_none = Chat(
        chat_id=-10077,
        title="继承群",
        is_active=True,
        proactive_enabled=True,
        proactive_mode="all",
        timezone="Asia/Shanghai",
        agent_max_iterations=None,
    )
    parsed = ProactiveTaskMeta(
        chat_id=-10077,
        message_id=1,
        user_id=2,
        speaker="A",
        text="help",
        track="utility",
        sub_type="utility",
        reply_to_parent_id=None,
        trigger_dt=datetime.now(UTC),
    )
    built = build_chat_config_if_eligible(chat_none, parsed)
    assert built is not None and built.agent_max_iterations is None

    chat_repo = AsyncMock()
    chat_repo.get_chat.return_value = chat_none
    llm_cfg = ResolvedLLMConfig(model="openai/gpt-4o-mini", api_key="k", api_base="https://api.test/v1")

    # ProactiveWorker 在 cfg 原有 12 但 DB 已改为 None 时应归零，且调用 agent_service.chat 不传 max_iterations
    cfg = PreparedChatConfig(
        chat_title="Old",
        timezone_str="Asia/Shanghai",
        custom_system_prompt=None,
        cooldown_sec=1800,
        min_msg_gap=20,
        max_daily_banter=3,
        chat_bot_id=None,
        agent_max_iterations=12,
    )
    worker = ProactiveWorker(session_factory=FakeSessionFactory(), redis_client=AsyncMock(), chat_repo=chat_repo)
    with (
        patch.object(worker, "_check_if_already_answered", new=AsyncMock(return_value=False)),
        patch("src.workers.proactive_worker.memory_service.build_working_memory", new=AsyncMock(return_value=[])),
        patch("src.workers.proactive_worker.resolve_chat_llm_config", new=AsyncMock(return_value=llm_cfg)),
        patch("src.workers.proactive_worker.resolve_chat_tts_config", new=AsyncMock(return_value=None)),
    ):
        await worker._load_execution_context(parsed, cfg, bot_id=1)
    assert cfg.agent_max_iterations is None
    prompts = SimpleNamespace(custom_system_prompt=None, user_prompt="hi", scene_instruction=None)
    with patch("src.workers.proactive_worker.agent_service.chat", new=AsyncMock(return_value="ok")) as pro_mock:
        await worker._generate_reply(parsed, cfg, [], llm_cfg, "Bot", prompts, "utility")
    assert "max_iterations" not in pro_mock.await_args.kwargs

    # 流控边界校验：0 / -1 / abc 拦截，1 和 20 放行；cb_flowctl_reset 非法 key 告警
    fsm = _make_fsm()
    sf = FakeSessionFactory()
    for bad_txt in ("0", "-1", "abc"):
        await fsm.set_state(AdminPanelInputState.waiting_config_value)
        await fsm.update_data(panel_chat_id=-10077, config_key="max_iterations", config_scope="agent_flow")
        m_bad = MagicMock(text=bad_txt, message_id=1, chat=MagicMock(id=123), bot=AsyncMock())
        m_bad.bot.send_message = AsyncMock()
        await handle_config_value_input(m_bad, fsm, sf, chat_repo=chat_repo)
        assert await fsm.get_state() == AdminPanelInputState.waiting_config_value
    chat_repo.update_agent_flow_control.assert_not_awaited()

    for ok_val in ("1", "20"):
        await fsm.set_state(AdminPanelInputState.waiting_config_value)
        await fsm.update_data(panel_chat_id=-10077, config_key="max_iterations", config_scope="agent_flow")
        m_ok = MagicMock(text=ok_val, message_id=2, chat=MagicMock(id=123), bot=AsyncMock())
        m_ok.bot.send_message = AsyncMock()
        await handle_config_value_input(m_ok, fsm, sf, chat_repo=chat_repo)
        assert await fsm.get_state() is None
        assert chat_repo.update_agent_flow_control.await_args.kwargs["agent_max_iterations"] == int(ok_val)

    cb_bad_rst = _make_callback("adm:flowreset:-10077:daily_limit")
    await cb_flowctl_reset(cb_bad_rst, fsm, sf, chat_repo=chat_repo)
    assert cb_bad_rst.answer.await_args.kwargs.get("show_alert") is True

    # 视觉子页保存/重置后返回 adm:gc:c:vision，且 _render_llmhub_text 实时展示新值
    store = GlobalConfigStore(repo=AsyncMock())
    await cb_gcfg_edit_start(_make_callback("adm:gc:e:vision_max_dimension"), fsm, config_store=store)
    msg_vis = MagicMock(text="2048", message_id=90, chat=MagicMock(id=123), bot=AsyncMock())
    msg_vis.bot.send_message = AsyncMock()
    await handle_gcfg_value_input(msg_vis, fsm, sf, config_store=store)
    assert store.get().vision_max_dimension == 2048
    vis_panel = msg_vis.bot.send_message.await_args_list[-1]
    assert "看图缩放与超时" in vis_panel.kwargs["text"]
    assert _all_buttons(vis_panel.kwargs["reply_markup"])[-1].callback_data == "adm:llmhub"

    global_config_store.override_for_test(vision_max_dimension=2048, vision_timeout=45.0)
    llmhub_text = _render_llmhub_text(None, [])
    assert "2048px" in llmhub_text and "45s" in llmhub_text

    # ChatRepository.update_agent_flow_control 传 None 时显式编译为 ON CONFLICT DO UPDATE SET agent_max_iterations
    real_repo = ChatRepository()
    captured = []
    sess = AsyncMock()
    sess.execute.side_effect = lambda stmt: captured.append(stmt)
    await real_repo.update_agent_flow_control(sess, chat_id=-10077, agent_max_iterations=None)
    compiled = str(captured[0].compile(dialect=postgresql.dialect()))
    assert "agent_max_iterations" in compiled
    assert "ON CONFLICT (chat_id) DO UPDATE SET" in compiled


@pytest.mark.asyncio
async def test_llm_timeout_global_config_wiring_and_llmhub_host_direct():
    """验证 llm_timeout 边界校验、Agent/Scorer 热生效以及托管于模型与供应商中心的完整编辑/重置回跳流程。"""
    from src.services.global_config_schema import GlobalConfigValidationError
    from src.services.llm_types import ResolvedScorerConfig
    from src.services.proactive.scorer import _build_scorer_request

    # 1. 默认值与边界校验 (0, 600]
    spec = GLOBAL_CONFIG_SPECS["llm_timeout"]
    assert GlobalConfigSnapshot().llm_timeout == 120.0
    assert parse_and_validate_config_input(spec, "180") == 180.0
    assert parse_and_validate_config_input(spec, "600") == 600.0
    for bad in ("0", "-10", "601", "nan", "inf"):
        with pytest.raises(GlobalConfigValidationError):
            parse_and_validate_config_input(spec, bad)

    # 2. Agent 与 ProactiveScorer 实时消费全局 llm_timeout
    global_config_store.override_for_test(llm_timeout=210.0)
    agent_req = AgentService._build_completion_request(
        ResolvedLLMConfig(model="gpt-4o", api_key="k", api_base="https://api.test/v1"),
        [{"role": "user", "content": "hi"}],
        [],
    )
    scorer_req = _build_scorer_request(
        ResolvedScorerConfig(model="gpt-4o-mini", api_key="k", api_base="https://api.test/v1"),
        [{"role": "user", "content": "hi"}],
    )
    assert agent_req.timeout == 210.0
    assert scorer_req.timeout == 210.0

    # 3. 模型与供应商中心展示对话调用超时与直连编辑按钮
    llm_text = _render_llmhub_text(None, [])
    assert "对话调用超时" in llm_text and "210s" in llm_text
    llm_btns = _all_buttons(_build_llmhub_keyboard(None, []))
    assert any(b.callback_data == "adm:gc:e:llm_timeout" and "210s" in b.text for b in llm_btns)

    # 4. host_direct 编辑、保存、重置、分类重定向与异常兜底均指向 adm:llmhub
    store = GlobalConfigStore(repo=AsyncMock())
    edit_cbs = [b.callback_data for b in _all_buttons(_build_gcfg_edit_keyboard(spec, store))]
    assert edit_cbs[-1] == "adm:llmhub"

    fsm = _make_fsm()
    sf = FakeSessionFactory()
    mock_llm_repo = AsyncMock()
    mock_llm_repo.get_binding.return_value = None
    mock_llm_repo.list_providers.return_value = []

    await cb_gcfg_edit_start(_make_callback("adm:gc:e:llm_timeout"), fsm, config_store=store)
    assert await fsm.get_state() == AdminGlobalConfigInputState.waiting_value

    msg_llm = MagicMock(text="180", message_id=91, chat=MagicMock(id=123), bot=AsyncMock())
    msg_llm.bot.send_message = AsyncMock()
    await handle_gcfg_value_input(
        msg_llm, fsm, sf, config_store=store, llm_repository=mock_llm_repo
    )
    assert store.get().llm_timeout == 180.0
    saved_panel_call = msg_llm.bot.send_message.await_args_list[-1]
    assert "模型与供应商管理" in saved_panel_call.kwargs["text"]
    assert "180s" in saved_panel_call.kwargs["text"]
    saved_kb_texts = [b.text for b in _all_buttons(saved_panel_call.kwargs["reply_markup"])]
    assert any("180s" in t for t in saved_kb_texts)

    cb_rst = _make_callback("adm:gc:r:llm_timeout")
    await cb_gcfg_reset(
        cb_rst, fsm, sf, config_store=store, llm_repository=mock_llm_repo
    )
    assert store.get().llm_timeout == 120.0
    assert "模型与供应商管理" in cb_rst.message.edit_text.await_args.args[0]
    assert "120s" in cb_rst.message.edit_text.await_args.args[0]

    cb_llm_cat = _make_callback("adm:gc:c:llm")
    await cb_gcfg_category(
        cb_llm_cat, fsm, session_factory=sf, config_store=store, llm_repository=mock_llm_repo
    )
    assert "模型与供应商管理" in cb_llm_cat.message.edit_text.await_args.args[0]

    cb_llm_no_sf = _make_callback("adm:gc:c:llm")
    await cb_gcfg_category(cb_llm_no_sf, fsm, session_factory=None, config_store=store)
    assert cb_llm_no_sf.answer.await_args.kwargs.get("show_alert") is True

    failing_repo = AsyncMock()
    failing_repo.get_binding.side_effect = RuntimeError("db error")
    cb_rst_fail = _make_callback("adm:gc:r:llm_timeout")
    await cb_gcfg_reset(
        cb_rst_fail, fsm, sf, config_store=store, llm_repository=failing_repo
    )
    cb_rst_fail.answer.assert_awaited_once()
    fb_cbs = [
        b.callback_data
        for b in _all_buttons(cb_rst_fail.message.edit_text.await_args.kwargs["reply_markup"])
    ]
    assert fb_cbs == ["adm:llmhub"]

    await cb_gcfg_edit_start(_make_callback("adm:gc:e:llm_timeout"), fsm, config_store=store)
    msg_llm_fail = MagicMock(text="150", message_id=92, chat=MagicMock(id=123), bot=AsyncMock())
    msg_llm_fail.bot.send_message = AsyncMock()
    await handle_gcfg_value_input(
        msg_llm_fail, fsm, sf, config_store=store, llm_repository=failing_repo
    )
    assert store.get().llm_timeout == 150.0
    save_fb_call = msg_llm_fail.bot.send_message.await_args_list[-1]
    save_fb_cbs = [b.callback_data for b in _all_buttons(save_fb_call.kwargs["reply_markup"])]
    assert save_fb_cbs == ["adm:llmhub"]

