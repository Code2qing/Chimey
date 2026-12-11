import logging
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.db.models import Chat
from src.services.ingestion import push_message_to_stream
from src.services.proactive.radar import ProactiveRadar
from src.services.proactive.scorer import ScorerDecision
from src.services.proactive.state import ProactiveStateManager
from src.services.proactive.system_one import SystemOneClient, SystemOneDecision
from src.workers.proactive_stream import ProactiveStreamEvaluator
from src.workers.proactive_worker import ProactiveWorker
from tests.conftest import FakeSessionFactory


@pytest.mark.asyncio
async def test_passes_read_only_gates_logs_at_debug_level_only(fake_redis, caplog):
    state = ProactiveStateManager(fake_redis)
    await fake_redis.set("tg:proactive:msg_counter:-1001", "2")

    with caplog.at_level(logging.INFO, logger="memoflow.proactive.state"):
        assert await state._passes_read_only_gates(-1001, "utility", 1800, min_message_gap=20) is False
    assert caplog.records == []

    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="memoflow.proactive.state"):
        assert await state._passes_read_only_gates(-1001, "utility", 1800, min_message_gap=20) is False
    assert any("发言间隔未达标" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_radar_and_system_one_emit_structured_logs_and_source(caplog):
    client = SystemOneClient(
        enabled=True,
        endpoint_url="http://127.0.0.1:8001",
        model="vega-stage1",
        threshold=0.6,
    )
    mock_resp = MagicMock()
    mock_resp.raise_for_status = MagicMock()
    mock_resp.json.return_value = {
        "model": "vega-stage1",
        "answers": {
            "intent": {
                "type": "choice",
                "choice": "chat",
                "confidence": 0.6,
                "probabilities": {"chat": 0.8, "utility": 0.2},
                "x_vega_route": "review",
            }
        },
    }
    mock_http = AsyncMock()
    mock_http.post.return_value = mock_resp
    mock_cm = AsyncMock()
    mock_cm.__aenter__.return_value = mock_http

    state = MagicMock()
    radar = ProactiveRadar(state, system_one_client=client, utility_delay_seconds=30.0)

    with (
        caplog.at_level(logging.INFO, logger="memoflow.proactive.radar"),
        patch("src.services.proactive.system_one.httpx.AsyncClient", return_value=mock_cm),
    ):
        res_skip = await radar.scan(
            chat_id=-1001,
            message_id=10,
            user_id=20,
            text="今天午饭吃得挺饱",
            allow_banter=False,
        )

    assert res_skip.matched is False
    assert "Stage 1 [system_one] 判定放行" in caplog.text
    assert "chat=-1001, message_id=10, choice=chat, p=0.200" in caplog.text

    caplog.clear()
    with caplog.at_level(logging.INFO, logger="memoflow.proactive.radar"):
        res_regex = await radar.scan(
            chat_id=-1001,
            message_id=11,
            user_id=21,
            text="请问这个报错怎么排查？",
            allow_banter=False,
        )
    assert res_regex.matched is True
    assert res_regex.source == "regex"
    assert "Stage 1 [regex] 命中实用求助 (chat=-1001, message_id=11)" in caplog.text


@pytest.mark.asyncio
async def test_push_message_to_stream_merges_media_meta_extra():
    mock_redis = AsyncMock()
    event = MagicMock()
    event.chat.id = -1001
    event.chat.title = "Test Chat"
    event.message_id = 999
    event.from_user.id = 888
    event.from_user.username = "memoflow_bot"
    event.from_user.full_name = "MemoFlow"
    event.from_user.is_bot = True
    event.reply_to_message = None
    event.text = "reply"
    event.caption = None
    event.photo = None
    event.document = None
    event.voice = None
    event.sticker = None
    event.video = None
    event.forward_origin = None
    event.date = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)

    stream_data = await push_message_to_stream(
        redis_client=mock_redis,
        message=event,
        is_self=True,
        media_meta_extra={"is_proactive": True, "proactive_trigger": "system_one"},
    )
    assert '"is_proactive": true' in stream_data["media_meta"]
    assert '"proactive_trigger": "system_one"' in stream_data["media_meta"]


@pytest.mark.asyncio
async def test_try_claim_pending_atomic_and_clear(fake_redis):
    state = ProactiveStateManager(fake_redis)
    assert await state.try_claim_pending(-1001, "utility", 30.0) is True
    assert await state.try_claim_pending(-1001, "utility", 30.0) is False
    assert await state.can_trigger_track(-1001, "utility", 60) is False
    await state.clear_pending(-1001, "utility")
    assert await state.is_pending(-1001, "utility") is False
    assert await state.try_claim_pending(-1001, "utility", 30.0) is True


@pytest.mark.asyncio
async def test_proactive_worker_stream_loop_retries_setup_group_and_drain(fake_redis):
    evaluator = MagicMock()
    evaluator.group_name = "proactive_radar_group"
    evaluator.setup_group = AsyncMock(side_effect=[ConnectionError("redis down"), None])
    evaluator.drain_pending = AsyncMock(return_value=2)
    worker = ProactiveWorker(
        redis_client=fake_redis,
        session_factory=FakeSessionFactory(AsyncMock()),
        poll_interval=0.01,
        stream_evaluator=evaluator,
    )

    async def _stop_after_consume():
        worker.running = False
        return 0

    evaluator.consume_once = AsyncMock(side_effect=_stop_after_consume)
    worker.running = True
    await worker._run_stream_loop()
    assert evaluator.setup_group.await_count == 2
    assert evaluator.drain_pending.await_count == 1
    assert evaluator.consume_once.await_count == 1


@pytest.mark.asyncio
async def test_negative_feedback_three_times_invalidates_proactive_cache(fake_redis):
    from src.bot.handlers.chat_helpers import apply_negative_feedback_penalty

    chat_id = -10055
    await fake_redis.set(f"tg:chat:{chat_id}:proactive_cfg", '{"enabled": true}')
    chat_repo = MagicMock()
    chat_repo.update_proactive_config = AsyncMock()
    session_factory = FakeSessionFactory(AsyncMock())
    state_mgr = ProactiveStateManager(fake_redis)
    await state_mgr.record_negative_feedback(chat_id, now_ts=1000.0)
    await state_mgr.record_negative_feedback(chat_id, now_ts=1001.0)
    with patch("src.services.proactive.state.time.time", return_value=1002.0):
        count = await apply_negative_feedback_penalty(session_factory, chat_repo, fake_redis, chat_id)
    assert count == 3
    assert chat_repo.update_proactive_config.await_args.kwargs["proactive_enabled"] is False
    assert f"tg:chat:{chat_id}:proactive_cfg" not in fake_redis.data


@pytest.mark.asyncio
async def test_chat_proactive_snapshot_zero_cooldown_and_fallback_quiet_hours(fake_redis):
    from src.bot.utils.chat_status import ChatProactiveSnapshot, get_chat_proactive_config

    chat = Chat(
        chat_id=-10077,
        title="Zero Cooldown",
        proactive_enabled=True,
        proactive_mode="balanced",
        proactive_cooldown_utility=0,
        proactive_cooldown_banter=0,
        proactive_quiet_hours="02:00-06:00",
    )
    snap = ChatProactiveSnapshot.from_chat(chat)
    assert snap.cooldown_utility == 0
    assert snap.cooldown_banter == 0
    assert snap.quiet_hours == "02:00-06:00"

    fallback = await get_chat_proactive_config(fake_redis, -10078, session_factory=None)
    assert fallback.quiet_hours is None


@pytest.mark.asyncio
async def test_stream_enqueue_and_worker_persist_proactive_attribution(fake_redis, caplog):
    chat_id = -10099
    chat = Chat(
        chat_id=chat_id,
        title="Obs Chat",
        is_active=True,
        proactive_enabled=True,
        proactive_mode="all",
        proactive_cooldown_utility=1800,
        proactive_cooldown_banter=7200,
        proactive_min_message_gap=1,
        proactive_max_daily_banter=3,
        proactive_utility_delay_seconds=0.0,
        proactive_quiet_hours=None,
        timezone="Asia/Shanghai",
        bot_id=8888,
    )
    await fake_redis.set(f"tg:proactive:msg_counter:{chat_id}", "10")

    sys_one = AsyncMock()
    sys_one.is_configured = True
    sys_one.evaluate_utility.return_value = SystemOneDecision(
        matched=True, choice="utility", utility_prob=0.83, latency_ms=42.0
    )
    state = ProactiveStateManager(fake_redis)
    radar = ProactiveRadar(state, system_one_client=sys_one, utility_delay_seconds=0.0)
    evaluator = ProactiveStreamEvaluator(
        redis_client=fake_redis,
        session_factory=FakeSessionFactory(),
        state_manager=state,
        radar=radar,
    )

    msg = {
        "chat_id": str(chat_id),
        "chat_title": "Obs Chat",
        "message_id": "555",
        "user_id": "12",
        "username": "alice",
        "full_name": "Alice",
        "reply_to_message_id": "",
        "text": "容器起不来一直报权限错",
        "media_type": "text",
        "media_meta": "{}",
        "created_at": datetime.now(UTC).isoformat(),
        "is_bot": "0",
        "is_self": "0",
        "is_invocation": "0",
        "bot_id": "8888",
    }
    with patch(
        "src.bot.utils.chat_status.default_chat_repo.get_chat",
        new_callable=AsyncMock,
        return_value=chat,
    ):
        assert await evaluator.evaluate_message(msg) is True

    due = await state.pop_due_tasks(limit=5)
    assert len(due) == 1
    assert due[0]["stage1_source"] == "system_one"
    assert due[0]["stage1_prob"] == pytest.approx(0.83)

    # Worker 执行后向 push_message_to_stream 透传主动发言标记，并记录 Stage 1 来源日志
    worker_state = AsyncMock()
    worker_state.check_cooldown_and_gate.return_value = True
    chat_repo = AsyncMock()
    chat_repo.get_chat.return_value = chat
    bot = MagicMock()
    bot.id = 8888
    bot.me = AsyncMock(return_value=MagicMock(id=8888, full_name="MemoFlow"))
    worker = ProactiveWorker(
        bot=bot,
        session_factory=FakeSessionFactory(),
        redis_client=fake_redis,
        state_manager=worker_state,
        chat_repo=chat_repo,
    )
    sent_msg = MagicMock(message_id=777)

    with (
        caplog.at_level(logging.INFO, logger="memoflow.proactive.worker"),
        patch.object(worker, "_check_if_already_answered", AsyncMock(return_value=False)),
        patch("src.workers.proactive_worker.memory_service.build_working_memory", AsyncMock(return_value=[])),
        patch("src.workers.proactive_worker.resolve_chat_llm_config", AsyncMock(return_value=MagicMock(effective_scorer=MagicMock()))),
        patch(
            "src.workers.proactive_worker.proactive_scorer.evaluate",
            AsyncMock(return_value=ScorerDecision(decision="UTILITY", confidence=0.91, reason="明确求助")),
        ),
        patch("src.workers.proactive_worker.agent_service.chat", AsyncMock(return_value="请检查卷挂载权限。")),
        patch("src.workers.proactive_worker.safe_send_message", AsyncMock(return_value=[sent_msg])),
        patch("src.workers.proactive_worker.push_message_to_stream", new_callable=AsyncMock) as mock_push,
    ):
        assert await worker.process_task(due[0]) is True

    assert "Stage1来源: system_one, p1=0.830" in caplog.text
    meta_extra = mock_push.await_args.kwargs["media_meta_extra"]
    assert meta_extra["is_proactive"] is True
    assert meta_extra["proactive_track"] == "utility"
    assert meta_extra["proactive_trigger"] == "system_one"
    assert meta_extra["proactive_stage1_prob"] == pytest.approx(0.83)
    assert meta_extra["proactive_target_message_id"] == 555
    assert meta_extra["proactive_reply_to_message_id"] == 555
