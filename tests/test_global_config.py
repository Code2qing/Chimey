"""全局运行期配置 Schema、进程内存写透缓存、加解密及服务热生效测试。"""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

import pytest
from cryptography.fernet import Fernet

from src.config import Settings, settings
from src.db.models import Chat, SystemConfig
from src.services.embedding import EmbeddingService
from src.services.global_config import GlobalConfigStore, get_global_config, global_config_store
from src.services.global_config_schema import (
    GLOBAL_CONFIG_SPECS,
    GlobalConfigValidationError,
    parse_and_validate_config_input,
)
from src.services.proactive.radar import ProactiveRadar
from src.services.proactive.state import ProactiveStateManager
from src.services.proactive.system_one import SystemOneClient
from src.services.search import HybridSearchService
from src.services.tools.web_search.factory import get_search_provider
from src.services.tools.web_search.providers.duckduckgo import DuckDuckGoSearchProvider
from src.services.tools.web_search.providers.tavily import TavilySearchProvider
from src.utils.crypto import encrypt_secret
from src.workers.embedding_worker import EmbeddingWorker
from src.workers.proactive_stream import ProactiveStreamEvaluator
from tests.conftest import FakeSessionFactory


def test_startup_settings_pruned_runtime_fields():
    """验证精简后的 Settings 不再包含已迁入全局配置/按群配置或废弃字段。"""
    removed_fields = (
        "INACTIVE_PROMPT_ADMIN_USERNAME",
        "LLM_MAX_ITERATIONS",
        "EMBEDDING_MODEL",
        "EMBEDDING_API_BASE",
        "EMBEDDING_API_KEY",
        "EMBEDDING_QUERY_INSTRUCTION",
        "RERANK_ENABLED",
        "RERANK_MODEL",
        "WEB_SEARCH_ENABLED",
        "TAVILY_API_KEY",
        "PROACTIVE_VELOCITY_WINDOW_SECONDS",
        "PROACTIVE_VELOCITY_MSG_THRESHOLD",
        "PROACTIVE_VELOCITY_USER_THRESHOLD",
        "PROACTIVE_UTILITY_DELAY_SECONDS",
        "PROACTIVE_BANTER_DELAY_SECONDS",
        "PROACTIVE_DEFAULT_MIN_MESSAGE_GAP",
        "PROACTIVE_DEFAULT_MAX_DAILY_BANTER",
        "PROACTIVE_REJECTION_COOLDOWN_SECONDS",
        "PROACTIVE_STAGE1_SYSTEMONE_ENABLED",
        "VISION_MAX_DIMENSION",
        "VISION_TIMEOUT",
        "TTS_TIMEOUT",
        "CHUNKER_RECENT_DAYS",
        "REDIS_STREAM_RETENTION_DAYS",
        "STREAM_PENDING_SWEEP_SECONDS",
    )
    for field_name in removed_fields:
        assert field_name not in Settings.model_fields

    # 必须保留的启动前置项
    for kept in (
        "TELEGRAM_BOT_TOKEN",
        "SUPER_ADMIN_IDS",
        "POSTGRES_HOST",
        "REDIS_HOST",
        "LLM_CONFIG_ENCRYPTION_KEY",
        "EMBEDDING_DIMENSIONS",
        "TELETHON_ENABLED",
    ):
        assert kept in Settings.model_fields


def test_global_config_specs_validation_and_parsing():
    """验证各类型全局配置解析与边界校验规则。"""
    # 整数下界
    assert parse_and_validate_config_input(GLOBAL_CONFIG_SPECS["llm_max_iterations"], "5") == 5
    with pytest.raises(GlobalConfigValidationError):
        parse_and_validate_config_input(GLOBAL_CONFIG_SPECS["llm_max_iterations"], "0")

    # 浮点区间 [0, 1]
    assert (
        parse_and_validate_config_input(
            GLOBAL_CONFIG_SPECS["proactive_stage1_systemone_threshold"], "0.75"
        )
        == 0.75
    )
    with pytest.raises(GlobalConfigValidationError):
        parse_and_validate_config_input(
            GLOBAL_CONFIG_SPECS["proactive_stage1_systemone_threshold"], "1.5"
        )

    # URL 协议校验
    assert (
        parse_and_validate_config_input(
            GLOBAL_CONFIG_SPECS["embedding_api_base"], "https://example.com/v1"
        )
        == "https://example.com/v1"
    )
    with pytest.raises(GlobalConfigValidationError):
        parse_and_validate_config_input(
            GLOBAL_CONFIG_SPECS["embedding_api_base"], "ftp://bad.host"
        )

    # 正则合法性校验与清空
    assert (
        parse_and_validate_config_input(
            GLOBAL_CONFIG_SPECS["proactive_utility_keywords_regex"], "求助|报错"
        )
        == "求助|报错"
    )
    assert (
        parse_and_validate_config_input(
            GLOBAL_CONFIG_SPECS["proactive_utility_keywords_regex"], "-"
        )
        is None
    )
    with pytest.raises(GlobalConfigValidationError):
        parse_and_validate_config_input(
            GLOBAL_CONFIG_SPECS["proactive_utility_keywords_regex"], "[invalid("
        )

    # multiline_str 还原 \n 并保留尾随空格，支持 '-' 清空
    assert (
        parse_and_validate_config_input(
            GLOBAL_CONFIG_SPECS["embedding_query_instruction"], r"Instruct: foo\nQuery: "
        )
        == "Instruct: foo\nQuery: "
    )
    assert (
        parse_and_validate_config_input(GLOBAL_CONFIG_SPECS["embedding_query_instruction"], "-")
        == ""
    )

    # optional_int 支持 '-' 清空
    assert parse_and_validate_config_input(GLOBAL_CONFIG_SPECS["embedding_recent_days"], "30") == 30
    assert parse_and_validate_config_input(GLOBAL_CONFIG_SPECS["embedding_recent_days"], "-") is None
    assert (
        parse_and_validate_config_input(GLOBAL_CONFIG_SPECS["chunker_single_message_max_length"], "800")
        == 800
    )
    with pytest.raises(GlobalConfigValidationError):
        parse_and_validate_config_input(GLOBAL_CONFIG_SPECS["chunker_single_message_max_length"], "10")


@pytest.mark.asyncio
async def test_global_config_store_load_encrypt_write_through_and_reset(monkeypatch):
    """验证启动预热解密、敏感 Key 加密落库、写透内存刷新与恢复默认。"""
    monkeypatch.setattr(settings, "LLM_CONFIG_ENCRYPTION_KEY", Fernet.generate_key().decode())
    fake_db: dict[str, SystemConfig] = {
        "llm_max_iterations": SystemConfig(key="llm_max_iterations", value="6", is_secret=False),
        "embedding_api_key": SystemConfig(
            key="embedding_api_key",
            value=encrypt_secret("sk-preloaded-key"),
            is_secret=True,
        ),
        "rerank_api_key": SystemConfig(
            key="rerank_api_key",
            value="corrupted-cipher-text",
            is_secret=True,
        ),
    }

    mock_repo = AsyncMock()
    mock_repo.get_all.side_effect = lambda _s: list(fake_db.values())

    async def _upsert(_s, key: str, value: str | None, is_secret: bool = False):
        fake_db[key] = SystemConfig(key=key, value=value, is_secret=is_secret)

    async def _delete(_s, key: str) -> bool:
        return fake_db.pop(key, None) is not None

    mock_repo.upsert_value.side_effect = _upsert
    mock_repo.delete_key.side_effect = _delete

    store = GlobalConfigStore(repo=mock_repo)
    sf = FakeSessionFactory()

    # 1. 启动预热：合法项生效、损坏密文自动回退默认值不崩
    snap = await store.load(sf)
    assert store.is_loaded is True
    assert snap.llm_max_iterations == 6
    assert snap.embedding_api_key == "sk-preloaded-key"
    assert snap.rerank_api_key == ""
    assert store.is_overridden("llm_max_iterations")
    assert not store.is_overridden("rerank_api_key")

    # 2. 写入新敏感 Key：DB 存密文，内存存明文
    saved = await store.set_raw_value(sf, "tavily_api_key", "tvly-live-secret-999")
    assert saved == "tvly-live-secret-999"
    assert store.get().tavily_api_key == "tvly-live-secret-999"
    assert fake_db["tavily_api_key"].value != "tvly-live-secret-999"
    assert fake_db["tavily_api_key"].is_secret is True

    # 3. 恢复默认：删 DB 行并还原内存快照
    await store.reset_value(sf, "llm_max_iterations")
    assert store.get().llm_max_iterations == 8
    assert "llm_max_iterations" not in fake_db
    assert not store.is_overridden("llm_max_iterations")


@pytest.mark.asyncio
async def test_global_config_secret_requires_encryption_key(monkeypatch):
    """未配置 LLM_CONFIG_ENCRYPTION_KEY 时保存敏感全局配置应抛出明确校验异常。"""
    monkeypatch.setattr(settings, "LLM_CONFIG_ENCRYPTION_KEY", None)
    mock_repo = AsyncMock()
    store = GlobalConfigStore(repo=mock_repo)
    with pytest.raises(GlobalConfigValidationError, match="LLM_CONFIG_ENCRYPTION_KEY"):
        await store.set_raw_value(FakeSessionFactory(), "embedding_api_key", "sk-abc")
    mock_repo.upsert_value.assert_not_awaited()


@pytest.mark.asyncio
async def test_services_hot_reload_from_global_config_memory_cache(fake_redis):
    """验证各单例服务在内存配置变更后零重启即时生效。"""
    emb = EmbeddingService()
    search = HybridSearchService(embedding_service=emb)
    sys_one = SystemOneClient()
    state = ProactiveStateManager(fake_redis)
    radar = ProactiveRadar(state, system_one_client=sys_one)
    embedder = EmbeddingWorker(session_factory=FakeSessionFactory(), embedding_service=emb)

    # 初始默认值
    assert emb.api_key == ""
    assert emb.is_enabled is False
    assert search.rerank_enabled is False
    assert sys_one.is_configured is False
    assert radar.max_text_length == 100
    assert embedder.recent_days == 90
    assert isinstance(get_search_provider(), DuckDuckGoSearchProvider)

    # 运行期修改全局内存配置
    global_config_store.override_for_test(
        embedding_enabled=True,
        embedding_api_key="sk-hot-key",
        embedding_model="@cf/qwen/qwen3-embedding-0.6b",
        embedding_recent_days=14,
        rerank_enabled=True,
        rerank_api_key="sk-rerank-hot",
        proactive_stage1_systemone_enabled=True,
        proactive_stage1_systemone_url="http://127.0.0.1:9000",
        proactive_stage1_max_text_length=40,
        proactive_utility_keywords_regex="特定暗号",
        tavily_api_key="tvly-hot-123",
        web_search_timeout=12.5,
    )

    assert emb.is_enabled is True
    assert emb.api_key == "sk-hot-key"
    assert emb.model == "@cf/qwen/qwen3-embedding-0.6b"
    assert search.rerank_enabled is True
    assert search.rerank_api_key == "sk-rerank-hot"
    assert sys_one.is_configured is True
    assert radar.max_text_length == 40
    assert radar.is_eligible_message("a" * 41, is_bot=False) is False
    assert radar.utility_pattern.search("触发特定暗号测试") is not None
    assert embedder.recent_days == 14
    with patch("src.services.tools.web_search.providers.tavily.AsyncTavilyClient"):
        prov = get_search_provider()
        assert isinstance(prov, TavilySearchProvider)
        assert prov.timeout == 12.5
    assert get_global_config().proactive_stage1_max_text_length == 40


@pytest.mark.asyncio
async def test_per_group_proactive_velocity_and_delay_cached_in_redis(fake_redis):
    """验证不同群组独立的热度门槛与迟滞延迟通过 Redis 快照缓存生效，互不串扰。"""
    chat_fast = Chat(
        chat_id=-1001,
        title="Fast Group",
        is_active=True,
        proactive_enabled=True,
        proactive_mode="all",
        proactive_min_message_gap=0,
        proactive_velocity_window_seconds=600,
        proactive_velocity_msg_threshold=2,
        proactive_velocity_user_threshold=2,
        proactive_utility_delay_seconds=15.0,
        proactive_banter_delay_seconds=3.0,
        proactive_quiet_hours=None,
        timezone="Asia/Shanghai",
    )
    chat_strict = Chat(
        chat_id=-1002,
        title="Strict Group",
        is_active=True,
        proactive_enabled=True,
        proactive_mode="all",
        proactive_min_message_gap=0,
        proactive_velocity_window_seconds=60,
        proactive_velocity_msg_threshold=10,
        proactive_velocity_user_threshold=5,
        proactive_utility_delay_seconds=90.0,
        proactive_banter_delay_seconds=25.0,
        proactive_quiet_hours=None,
        timezone="Asia/Shanghai",
    )
    chats_map = {-1001: chat_fast, -1002: chat_strict}
    state = ProactiveStateManager(fake_redis)
    radar = ProactiveRadar(state)
    evaluator = ProactiveStreamEvaluator(
        redis_client=fake_redis,
        session_factory=FakeSessionFactory(),
        state_manager=state,
        radar=radar,
    )

    def _make_msg(cid: int, mid: int, uid: int, text: str) -> dict[str, str]:
        return {
            "chat_id": str(cid),
            "message_id": str(mid),
            "user_id": str(uid),
            "full_name": f"User{uid}",
            "text": text,
            "media_type": "text",
            "media_meta": "{}",
            "created_at": datetime.now(UTC).isoformat(),
            "is_bot": "0",
            "is_self": "0",
            "is_invocation": "0",
        }

    with patch(
        "src.bot.utils.chat_status.default_chat_repo.get_chat",
        new=AsyncMock(side_effect=lambda _s, cid: chats_map.get(cid)),
    ) as mock_get_chat:
        # 群 -1001：第 1 条普通消息不触发，第 2 条来自第 2 位群友即触发热聊且延迟 3s
        assert await evaluator.evaluate_message(_make_msg(-1001, 1, 10, "今天天气真好啊")) is False
        assert await evaluator.evaluate_message(_make_msg(-1001, 2, 11, "晚上一起去吃饭吧")) is True
        # 群 -1002：同样 2 条 2 人远未达到 10 条 / 5 人门槛，不触发
        assert await evaluator.evaluate_message(_make_msg(-1002, 1, 10, "今天天气真好啊")) is False
        assert await evaluator.evaluate_message(_make_msg(-1002, 2, 11, "晚上一起去吃饭吧")) is False
        # 每个群仅回源查询 DB 一次，后续全部命中 Redis 缓存
        assert mock_get_chat.await_count == 2
        assert await fake_redis.get("tg:chat:-1001:proactive_cfg") is not None
        assert await fake_redis.get("tg:chat:-1002:proactive_cfg") is not None

        # 群 -1001 热度窗口为 600s，Redis ZSet TTL 应动态延长至 660s（不被写死的 360s 截断）
        assert fake_redis.ttls["tg:proactive:velocity:-1001"] == 660

        # 群 -1002 触发实用求助时采用本群 90s 延迟
        assert await evaluator.evaluate_message(_make_msg(-1002, 3, 12, "请问怎么配置这个环境？")) is True
        assert fake_redis.ttls["tg:proactive:pending:-1002:utility"] == 90
        assert fake_redis.ttls["tg:proactive:pending:-1001:banter"] == 3


def test_alembic_revisions_fit_varchar_32_and_single_head():
    """静态护栏：确保所有 Alembic 迁移 revision ID <= 32 字符且迁移链无断链/多头。"""
    import ast
    from pathlib import Path

    versions_dir = Path(__file__).resolve().parent.parent / "alembic" / "versions"
    revisions: dict[str, str | None] = {}
    for py_file in sorted(versions_dir.glob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        rev = None
        down_rev = None
        for node in tree.body:
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                if node.target.id == "revision" and isinstance(node.value, ast.Constant):
                    rev = node.value.value
                elif node.target.id == "down_revision" and isinstance(node.value, ast.Constant):
                    down_rev = node.value.value
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and isinstance(node.value, ast.Constant):
                        if target.id == "revision":
                            rev = node.value.value
                        elif target.id == "down_revision":
                            down_rev = node.value.value
        assert isinstance(rev, str) and len(rev) <= 32, (
            f"{py_file.name} revision={rev!r} 超过 PG alembic_version VARCHAR(32) 上限"
        )
        revisions[rev] = down_rev

    down_targets = {d for d in revisions.values() if d is not None}
    heads = [r for r in revisions if r not in down_targets]
    assert len(heads) == 1, f"Alembic 存在多个 head: {heads}"
    for rev, down in revisions.items():
        if down is not None:
            assert down in revisions, f"{rev} 引用了不存在的 down_revision={down!r}"


@pytest.mark.asyncio
async def test_proactive_cooldown_zero_deletes_key_without_redis_error(fake_redis):
    """退避冷静期设为 0 时应删除残留退避键而不触发 Redis EX 0 错误。"""
    state = ProactiveStateManager(fake_redis)
    await state.set_rejection_cooldown(chat_id=-1001, track="utility", cooldown_seconds=60)
    assert await fake_redis.exists("tg:proactive:rejection:-1001:utility") == 1

    await state.set_rejection_cooldown(chat_id=-1001, track="utility", cooldown_seconds=0)
    assert await fake_redis.exists("tg:proactive:rejection:-1001:utility") == 0

    await state.set_llm_failure_cooldown(chat_id=-1001, track="banter", cooldown_seconds=60)
    await state.set_llm_failure_cooldown(chat_id=-1001, track="banter", cooldown_seconds=0)
    assert await fake_redis.exists("tg:proactive:rejection:-1001:banter") == 0


@pytest.mark.asyncio
async def test_global_config_store_concurrency_rollback_and_url_bounds():
    """验证并发写锁串行化、DB 回滚不污染内存、bool 回默认清自定义与 URL/上界校验。"""
    import asyncio

    db_state: dict[str, str | None] = {}
    mock_repo = AsyncMock()

    async def slow_upsert(_s, key: str, value: str | None, is_secret: bool = False):
        await asyncio.sleep(0.01)
        db_state[key] = value

    async def slow_delete(_s, key: str) -> bool:
        await asyncio.sleep(0.01)
        return db_state.pop(key, None) is not None

    mock_repo.upsert_value.side_effect = slow_upsert
    mock_repo.delete_key.side_effect = slow_delete

    store = GlobalConfigStore(repo=mock_repo)
    sf = FakeSessionFactory()

    # 并发写同一键：最终内存与 DB 保持一致
    await asyncio.gather(
        store.set_value(sf, "llm_max_iterations", 5),
        store.set_value(sf, "llm_max_iterations", 9),
    )
    assert str(store.get().llm_max_iterations) == db_state["llm_max_iterations"]

    # 并发 toggle 两次：开关回到默认 False 且自动清除自定义键
    await asyncio.gather(
        store.toggle_bool(sf, "web_search_enabled"),
        store.toggle_bool(sf, "web_search_enabled"),
    )
    assert store.get().web_search_enabled is False
    assert "web_search_enabled" not in db_state
    assert not store.is_overridden("web_search_enabled")

    # DB 抛异常回滚时内存不被污染
    mock_repo.upsert_value.side_effect = RuntimeError("db down")
    prev_val = store.get().llm_max_iterations
    with pytest.raises(RuntimeError, match="db down"):
        await store.set_value(sf, "llm_max_iterations", 12)
    assert store.get().llm_max_iterations == prev_val

    # URL netloc 与数值上界校验
    with pytest.raises(GlobalConfigValidationError):
        parse_and_validate_config_input(GLOBAL_CONFIG_SPECS["embedding_api_base"], "https://")
    with pytest.raises(GlobalConfigValidationError):
        parse_and_validate_config_input(
            GLOBAL_CONFIG_SPECS["embedding_api_base"], "https://api.example.com/v1 bad"
        )
    with pytest.raises(GlobalConfigValidationError):
        parse_and_validate_config_input(GLOBAL_CONFIG_SPECS["redis_stream_retention_days"], "99999")
    with pytest.raises(GlobalConfigValidationError):
        await store.set_value(sf, "llm_max_iterations", 999)


@pytest.mark.asyncio
async def test_system_config_repo_upsert_refreshes_updated_at():
    """验证 ON CONFLICT DO UPDATE SQL 显式刷新 updated_at 字段。"""
    from sqlalchemy.dialects import postgresql

    from src.db.repositories.system_config import SystemConfigRepository

    repo = SystemConfigRepository()
    captured = []
    session = AsyncMock()
    session.execute.side_effect = lambda stmt: captured.append(stmt)
    await repo.upsert_value(session, key="llm_max_iterations", value="5", is_secret=False)
    sql = str(captured[0].compile(dialect=postgresql.dialect()))
    assert "ON CONFLICT (key) DO UPDATE SET" in sql
    assert "updated_at = now()" in sql


@pytest.mark.asyncio
async def test_chat_proactive_cache_legacy_corrupt_and_bot_election_invalidation(fake_redis):
    """验证旧缓存兼容、脏缓存回源修复、以及自动竞选 Bot 后失效 proactive_cfg 缓存。"""
    import json

    from src.bot.utils.chat_status import get_chat_proactive_config, get_or_elect_chat_bot

    # 1. 旧版缓存缺新增 5 字段时正确补齐默认值，不回源 DB
    legacy_payload = {
        "is_active": True,
        "proactive_enabled": True,
        "proactive_mode": "utility_only",
        "cooldown_utility": 900,
    }
    await fake_redis.set("tg:chat:-2001:proactive_cfg", json.dumps(legacy_payload))
    mock_repo = AsyncMock()
    snap = await get_chat_proactive_config(
        fake_redis, -2001, session_factory=FakeSessionFactory(), chat_repo=mock_repo
    )
    assert snap.is_active is True
    assert snap.proactive_mode == "utility_only"
    assert snap.velocity_window_seconds == 120
    assert snap.velocity_msg_threshold == 20
    assert snap.utility_delay_seconds == 60.0
    mock_repo.get_chat.assert_not_awaited()

    # 2. 损坏/空 JSON 以及非法数值字段均触发回源 DB 并覆写修复缓存
    await fake_redis.set("tg:chat:-2002:proactive_cfg", "{}")
    db_chat = Chat(
        chat_id=-2002,
        title="Recovered",
        is_active=True,
        proactive_enabled=True,
        proactive_mode="all",
        proactive_velocity_window_seconds=240,
        timezone="Asia/Shanghai",
    )
    mock_repo.get_chat.return_value = db_chat
    recovered = await get_chat_proactive_config(
        fake_redis, -2002, session_factory=FakeSessionFactory(), chat_repo=mock_repo
    )
    assert recovered.is_active is True
    assert recovered.velocity_window_seconds == 240
    mock_repo.get_chat.assert_awaited_once()

    await fake_redis.set(
        "tg:chat:-2002:proactive_cfg",
        json.dumps({"is_active": True, "proactive_enabled": True, "cooldown_utility": "abc"}),
    )
    recovered_bad_num = await get_chat_proactive_config(
        fake_redis, -2002, session_factory=FakeSessionFactory(), chat_repo=mock_repo
    )
    assert recovered_bad_num.velocity_window_seconds == 240
    assert mock_repo.get_chat.await_count == 2

    # 3. 竞选新 Bot 持久化后应失效 proactive_cfg 缓存
    await fake_redis.set("tg:chat:-2003:proactive_cfg", json.dumps(legacy_payload))
    with (
        patch("src.bot.utils.chat_status._query_chat_bot_id_from_db", new=AsyncMock(return_value=None)),
        patch("src.bot.utils.chat_status._persist_chat_bot_id", new=AsyncMock()),
    ):
        elected = await get_or_elect_chat_bot(fake_redis, -2003, current_bot_id=777)
    assert elected == 777
    assert await fake_redis.get("tg:chat:-2003:proactive_cfg") is None


@pytest.mark.asyncio
async def test_proactive_worker_stage2_aborts_and_invalidates_when_db_chat_disabled(fake_redis):
    """Redis 缓存滞后但 DB 已停用群时，Stage 2 应中止发言并失效脏缓存。"""
    import json

    from src.workers.proactive_prompts import PreparedChatConfig, ProactiveTaskMeta
    from src.workers.proactive_worker import ProactiveWorker

    chat_id = -3001
    await fake_redis.set(
        f"tg:chat:{chat_id}:proactive_cfg",
        json.dumps({"is_active": True, "proactive_enabled": True, "proactive_mode": "all"}),
    )
    disabled_chat = Chat(
        chat_id=chat_id,
        title="Disabled In DB",
        is_active=True,
        proactive_enabled=False,
        proactive_mode="all",
        timezone="Asia/Shanghai",
    )
    mock_repo = AsyncMock()
    mock_repo.get_chat.return_value = disabled_chat

    worker = ProactiveWorker(
        session_factory=FakeSessionFactory(),
        redis_client=fake_redis,
        chat_repo=mock_repo,
    )
    parsed = ProactiveTaskMeta(
        chat_id=chat_id,
        message_id=10,
        user_id=20,
        speaker="Alice",
        text="hello",
        track="banter",
        sub_type="hot_velocity",
        reply_to_parent_id=None,
        trigger_dt=datetime.now(UTC),
    )
    cfg = PreparedChatConfig(
        chat_title="Telegram Group",
        timezone_str="Asia/Shanghai",
        custom_system_prompt=None,
        cooldown_sec=7200,
        min_msg_gap=20,
        max_daily_banter=3,
        chat_bot_id=None,
    )
    res = await worker._load_execution_context(parsed, cfg, bot_id=1)
    assert res is None
    assert await fake_redis.get(f"tg:chat:{chat_id}:proactive_cfg") is None


@pytest.mark.asyncio
async def test_pr39_review_fixes_deprecated_env_required_str_default_delete_and_error_log(
    tmp_path, caplog, monkeypatch
):
    """覆盖 PR #39 评审修复：废弃 env 检测、阈值 20 对齐、必填 str 拒 '-'、全类型回默认删键与解密失败 error 汇总。"""
    import logging

    from src.bot.handlers.admin.consts import ADVANCED_CONFIG_ITEMS
    from src.bot.utils.chat_status import DEFAULT_PROACTIVE_VELOCITY_MSG_THRESHOLD
    from src.config import find_deprecated_env_vars
    from src.services.global_config_schema import validate_typed_config_value

    # S2: 阈值 20 常量与文案统一
    assert DEFAULT_PROACTIVE_VELOCITY_MSG_THRESHOLD == 20
    assert "默认 20" in ADVANCED_CONFIG_ITEMS["velocity_msgs"][2]

    # S1: 检测环境与 .env 中的废弃运行期变量（忽略空值和有效启动项）
    env_file = tmp_path / ".env"
    env_file.write_text(
        "TELEGRAM_BOT_TOKEN=abc\nEMBEDDING_API_KEY=sk-old\nTAVILY_API_KEY=\n",
        encoding="utf-8",
    )
    hits = find_deprecated_env_vars(
        env={"RERANK_ENABLED": "true", "POSTGRES_HOST": "localhost"},
        env_file=env_file,
    )
    assert hits == ["EMBEDDING_API_KEY", "RERANK_ENABLED"]

    # M1: 必填 str 项拒绝 CLEAR_TOKENS ('-', '无', 'none')
    for token in ("-", "无", "none"):
        with pytest.raises(GlobalConfigValidationError, match="必填项"):
            parse_and_validate_config_input(
                GLOBAL_CONFIG_SPECS["proactive_stage1_systemone_model"], token
            )
        with pytest.raises(GlobalConfigValidationError, match="必填项"):
            validate_typed_config_value(
                GLOBAL_CONFIG_SPECS["proactive_stage1_systemone_model"], token
            )

    # M2: int 写回默认值 (8) 时自动删 DB 键并移除自定义标记
    mock_repo = AsyncMock()
    store = GlobalConfigStore(repo=mock_repo)
    sf = FakeSessionFactory()
    await store.set_value(sf, "llm_max_iterations", 6)
    assert store.is_overridden("llm_max_iterations")
    await store.set_value(sf, "llm_max_iterations", 8)
    assert not store.is_overridden("llm_max_iterations")
    mock_repo.delete_key.assert_awaited_once()

    # M4: 启动预热敏感项解密失败时额外记录 ERROR 汇总
    monkeypatch.setattr(settings, "LLM_CONFIG_ENCRYPTION_KEY", Fernet.generate_key().decode())
    mock_repo.get_all.return_value = [
        SystemConfig(key="embedding_api_key", value="bad-token", is_secret=True),
    ]
    with caplog.at_level(logging.ERROR, logger="chimey.global_config"):
        await store.load(sf)
    assert any(
        r.levelno == logging.ERROR and "embedding_api_key" in r.getMessage()
        for r in caplog.records
    )
