import argparse
import random
from datetime import UTC, datetime, timedelta

import pytest

from scripts.vega_dataset_helpers import (
    MessageRecord,
    build_sample_state,
    build_teacher_messages,
    classify_sample_bucket,
    compute_bucket_quotas,
    dedupe_records_by_identity,
    is_eligible_training_row,
    load_jsonl,
    parse_teacher_label,
    split_chronologically,
    to_fit_row,
    write_jsonl,
)
from scripts.vega_dataset_labeler import export_splits
from scripts.vega_dataset_sampler import _collect_slice_candidates, _interleave_chat_anchors


def _make_record(
    *,
    message_id: int = 10,
    text: str = "这条报错 permission denied 怎么解",
    media_type: str = "text",
    media_meta: dict | None = None,
    is_bot: bool = False,
    is_self: bool = False,
    reply_to: int | None = None,
    offset_minutes: int = 0,
) -> MessageRecord:
    base = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
    return MessageRecord(
        id=message_id,
        chat_id=-1001,
        message_id=message_id,
        user_id=100 + message_id,
        speaker=f"群友{message_id}",
        text=text,
        reply_to_message_id=reply_to,
        media_type=media_type,
        media_meta=media_meta or {},
        created_at=base + timedelta(minutes=offset_minutes),
        is_bot=is_bot,
        is_self=is_self,
    )


def test_is_eligible_training_row_filters_noise_and_invocations():
    bots = {"memoflow_bot"}
    bot_msg_ids = {99}

    assert is_eligible_training_row(_make_record(), bots, bot_msg_ids) is True
    assert is_eligible_training_row(_make_record(is_bot=True), bots, bot_msg_ids) is False
    assert is_eligible_training_row(_make_record(is_self=True), bots, bot_msg_ids) is False
    assert is_eligible_training_row(_make_record(media_type="sticker"), bots, bot_msg_ids) is False
    assert is_eligible_training_row(_make_record(media_type="voice"), bots, bot_msg_ids) is False
    assert is_eligible_training_row(
        _make_record(media_type="photo", text="[图片]"), bots, bot_msg_ids
    ) is False
    assert is_eligible_training_row(
        _make_record(media_meta={"forward_origin": {"type": "user"}}), bots, bot_msg_ids
    ) is False
    assert is_eligible_training_row(_make_record(text="/help"), bots, bot_msg_ids) is False
    assert is_eligible_training_row(_make_record(text="好的"), bots, bot_msg_ids) is False
    assert is_eligible_training_row(
        _make_record(text="@MemoFlow_Bot 帮我看看"), bots, bot_msg_ids
    ) is False
    assert is_eligible_training_row(
        _make_record(text="再帮我查一下", reply_to=99), bots, bot_msg_ids
    ) is False
    assert is_eligible_training_row(_make_record(text="测" * 100), bots, bot_msg_ids) is True
    assert is_eligible_training_row(_make_record(text="测" * 101), bots, bot_msg_ids) is False
    assert (
        is_eligible_training_row(_make_record(text="测" * 300), bots, bot_msg_ids, max_text_length=0)
        is True
    )
    assert (
        is_eligible_training_row(_make_record(text="测" * 300), bots, bot_msg_ids, max_text_length=-5)
        is True
    )


def test_classify_sample_bucket_and_quotas():
    assert classify_sample_bucket("请问 pgvector 怎么配置") == "regex_hit"
    assert classify_sample_bucket("刚升级完一直报错 502") == "semantic_probe"
    assert classify_sample_bucket("你确定不是在逗我？") == "question_noise"
    assert classify_sample_bucket("今天天气不错适合摸鱼") == "casual_chatter"

    quotas = compute_bucket_quotas(1000)
    assert sum(quotas.values()) == 1000
    assert quotas["semantic_probe"] == 350


def test_s1_semantic_probe_restoration_and_quota_edge_cases():
    import scripts.vega_dataset_helpers as vdh

    assert vdh.classify_sample_bucket("服务器突然挂了") == "semantic_probe"
    assert vdh.classify_sample_bucket("这个按钮怎么弄啊") == "semantic_probe"
    assert vdh.classify_sample_bucket("配置升级一下502超时bug版本发布") == "casual_chatter"
    assert sum(vdh.compute_bucket_quotas(0).values()) == 0
    assert sum(vdh.compute_bucket_quotas(-5).values()) == 0
    q2 = vdh.compute_bucket_quotas(2)
    assert sum(q2.values()) == 2 and all(v in (0, 1) for v in q2.values())


def test_split_chronologically_normalizes_mixed_timezones():
    import scripts.vega_dataset_helpers as vdh

    rows = [
        {"chat_id": -1, "message_id": 1, "bucket": "casual_chatter", "created_at": "2026-09-20T09:00:00Z", "state": "s1", "intent": "chat"},
        {"chat_id": -1, "message_id": 2, "bucket": "casual_chatter", "created_at": "2026-09-20T18:00:00+08:00", "state": "s2", "intent": "chat"},
        {"chat_id": -1, "message_id": 3, "bucket": "casual_chatter", "created_at": "2026-09-20T11:00:00", "state": "s3", "intent": "chat"},
        {"chat_id": -1, "message_id": 4, "bucket": "casual_chatter", "created_at": "2026-09-20T20:00:00+08:00", "state": "s4", "intent": "chat"},
        {"chat_id": -1, "message_id": 5, "bucket": "casual_chatter", "created_at": "2026-09-20T13:00:00Z", "state": "s5", "intent": "utility"},
    ]
    train, cal, eval_rows = vdh.split_chronologically(rows)
    assert [r["message_id"] for r in train + cal + eval_rows] == [1, 2, 3, 4, 5]


def test_export_splits_handles_none_confidence_and_missing_fields(tmp_path):
    audit_path = tmp_path / "labeled_audit.jsonl"
    import scripts.vega_dataset_helpers as vdh

    rows = [
        {"chat_id": -1, "message_id": i, "bucket": "casual_chatter", "created_at": f"2026-09-20T0{i}:00:00Z", "state": f"U{i}: msg", "intent": "chat", "teacher_confidence": None if i == 1 else 0.9}
        for i in range(1, 5)
    ]
    vdh.write_jsonl(audit_path, rows)
    args = argparse.Namespace(out_dir=str(tmp_path), min_teacher_confidence=0.75, drop_low_confidence=True, train_ratio=0.5, cal_ratio=0.25)
    export_splits(args)
    assert len(vdh.load_jsonl(tmp_path / "train.jsonl")) >= 1

    vdh.write_jsonl(audit_path, [{"chat_id": -1, "message_id": 9}])
    with pytest.raises(SystemExit):
        export_splits(args)


@pytest.mark.asyncio
async def test_sampler_context_window_zero_and_active_filter():
    from unittest.mock import AsyncMock, MagicMock, patch

    import scripts.vega_dataset_helpers as vdh
    import scripts.vega_dataset_sampler as vds

    target = _make_record(message_id=50, text="求助一下这个问题", offset_minutes=1)
    window = [_make_record(message_id=49, text="前一条上下文", offset_minutes=0), target]
    args = argparse.Namespace(context_minutes=5, hindsight_minutes=5, context_window=0, hindsight_window=2)
    with patch("scripts.vega_dataset_sampler._fetch_context_window", new=AsyncMock(return_value=window)):
        item = await vds._build_candidate_item(AsyncMock(), target, "regex_hit", "Group", set(), args)
    assert "[最近上文]" not in item["state"]

    executed = []
    mock_res = MagicMock()
    mock_res.all.return_value = []
    mock_session = AsyncMock()
    mock_session.execute = AsyncMock(side_effect=lambda stmt: executed.append(str(stmt)) or mock_res)
    await vds._fetch_candidate_chats(mock_session, [-1001], active_only=True)
    assert "chats.chat_id IN" in executed[0] and "chats.is_active IS true" in executed[0]
    assert "ORDER BY chats.chat_id ASC" in executed[0]
    assert vdh.classify_sample_bucket("怎么弄") == "semantic_probe"


def test_build_sample_state_and_teacher_prompt_isolation():
    p1 = _make_record(message_id=1, text="a" * 300, offset_minutes=1)
    target = _make_record(message_id=2, text="这报错咋整", offset_minutes=2)
    state = build_sample_state(target, [p1])
    assert state.startswith("[最近上文]\n")
    assert f"群友1: {'a' * 240}\n" in state
    assert "[待判断消息]\n群友2: 这报错咋整" in state

    msgs = build_teacher_messages(state, ["群友3: 改下权限就好"], chat_title="技术交流群")
    assert len(msgs) == 2
    assert "技术交流群" in msgs[1]["content"]
    assert "改下权限就好" in msgs[1]["content"]
    assert "改下权限就好" not in state


def test_parse_teacher_label_and_chronological_split():
    assert parse_teacher_label('{"label": "utility", "confidence": 0.92, "reason": "故障求助"}') == (
        "utility",
        0.92,
        "故障求助",
    )
    assert parse_teacher_label(
        '```json\n{"label": "CHAT", "confidence": 1.5, "reason": "反问"}\n```'
    ) == ("chat", 1.0, "反问")
    assert parse_teacher_label("not json") is None
    assert parse_teacher_label('{"label": "unknown"}') is None

    rows = [
        {
            "created_at": f"2026-11-01T12:{9 - i:02d}:00+00:00",
            "message_id": 100 - i,
            "state": f"state-{9 - i}",
            "intent": "utility" if i % 2 == 0 else "chat",
        }
        for i in range(10)
    ]
    train, cal, eval_rows = split_chronologically(rows, train_ratio=0.6, cal_ratio=0.2)
    assert len(train) == 6
    assert len(cal) == 2
    assert len(eval_rows) == 2
    assert train[-1]["created_at"] < cal[0]["created_at"] < eval_rows[0]["created_at"]
    assert to_fit_row(train[0]) == {"state": "state-0", "expected": {"intent": "chat"}}

    with pytest.raises(ValueError):
        split_chronologically(rows, train_ratio=0.8, cal_ratio=0.2)

    # 后写入的修订记录应覆盖同一 (chat_id, message_id) 的旧标签
    deduped = dedupe_records_by_identity([
        {"chat_id": -1001, "message_id": 10, "intent": "chat"},
        {"chat_id": -1001, "message_id": 11, "intent": "chat"},
        {"chat_id": -1001, "message_id": 10, "intent": "utility"},
    ])
    assert deduped == [
        {"chat_id": -1001, "message_id": 10, "intent": "utility"},
        {"chat_id": -1001, "message_id": 11, "intent": "chat"},
    ]


def test_interleave_chat_anchors_shuffles_slices_deterministically():
    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    t1 = t0 + timedelta(days=23)
    bounds = [
        (-1001, "群A", t0, t1),
        (-1002, "群B", t0, t1),
    ]

    assert _interleave_chat_anchors(bounds, 0) == []
    assert _interleave_chat_anchors([], 10) == []

    first = _interleave_chat_anchors(bounds, 24, rng=random.Random(42))
    second = _interleave_chat_anchors(bounds, 24, rng=random.Random(42))
    assert first == second
    assert len(first) == 48

    # 保持多群轮询交错
    assert [cid for cid, _, _ in first[:4]] == [-1001, -1002, -1001, -1002]

    # 同群内部覆盖全部 24 个等分时间点，但不再严格按最早到最晚单调排列
    expected_times = {t0 + timedelta(days=i) for i in range(24)}
    chat_a_times = [dt for cid, _, dt in first if cid == -1001]
    assert set(chat_a_times) == expected_times
    assert chat_a_times != sorted(chat_a_times)
    # 提前截止（仅看前 1/4 切片）时即能同时覆盖前后半程历史
    assert any(dt >= t0 + timedelta(days=12) for dt in chat_a_times[:6])
    assert any(dt < t0 + timedelta(days=12) for dt in chat_a_times[:6])


def test_collect_slice_candidates_avoids_reply_chain_probe_pollution():
    channel_post = _make_record(
        message_id=100,
        text="频道推送：新版本发布了",
        media_meta={"forward_origin": "channel"},
    )
    comment_1 = _make_record(message_id=101, reply_to=100, text="笑死我了这也太离谱了")
    comment_2 = _make_record(message_id=102, reply_to=101, text="你确定不是在开玩笑？")
    comment_3 = _make_record(message_id=103, reply_to=102, text="确实看着挺离谱的")
    probe_msg = _make_record(message_id=104, reply_to=100, text="按他说的配置改了还是报错 502")

    quotas = {"regex_hit": 5, "semantic_probe": 5, "question_noise": 5, "casual_chatter": 5}
    buckets = {k: [] for k in quotas}
    picked = _collect_slice_candidates(
        [channel_post, comment_1, comment_2, comment_3, probe_msg],
        bot_usernames=set(),
        bot_parent_ids=set(),
        quotas=quotas,
        buckets=buckets,
        seen_keys=set(),
        rng=random.Random(42),
    )

    by_id = {row.message_id: bucket for row, bucket in picked}
    assert 100 not in by_id
    assert by_id[101] == "casual_chatter"
    assert by_id[102] == "question_noise"
    assert by_id[103] == "casual_chatter"
    assert by_id[104] == "semantic_probe"


def test_split_chronologically_stratifies_chat_and_bucket_without_leakage():
    # 模拟不同群与不同分桶分布在完全不相交的时间段
    records = []
    for i in range(10):
        records.append({
            "chat_id": -1001,
            "bucket": "casual_chatter",
            "created_at": f"2025-07-{10 + i:02d}T12:00:00+00:00",
            "message_id": 100 + i,
            "state": f"old-chat-{i}",
            "intent": "chat",
        })
    for i in range(10):
        records.append({
            "chat_id": -1002,
            "bucket": "question_noise",
            "created_at": f"2026-10-{10 + i:02d}T12:00:00+00:00",
            "message_id": 200 + i,
            "state": f"new-chat-{i}",
            "intent": "utility" if i % 2 == 0 else "chat",
        })
    # 增加仅 2 条的极小分层，验证分配均衡且保留时序
    records.extend([
        {
            "chat_id": -1001,
            "bucket": "regex_hit",
            "created_at": "2026-01-01T10:00:00+00:00",
            "message_id": 301,
            "state": "tiny-1",
            "intent": "utility",
        },
        {
            "chat_id": -1001,
            "bucket": "regex_hit",
            "created_at": "2026-01-02T10:00:00+00:00",
            "message_id": 302,
            "state": "tiny-2",
            "intent": "utility",
        },
    ])

    train, cal, eval_rows = split_chronologically(records, train_ratio=0.6, cal_ratio=0.2)
    assert len(train) == 13
    assert len(cal) == 5
    assert len(eval_rows) == 4

    # 两个主要 (chat_id, bucket) 分层均同时出现在三个子集且严格保序
    for cid, bkt in [(-1001, "casual_chatter"), (-1002, "question_noise")]:
        t_dates = [r["created_at"] for r in train if r["chat_id"] == cid and r["bucket"] == bkt]
        c_dates = [r["created_at"] for r in cal if r["chat_id"] == cid and r["bucket"] == bkt]
        e_dates = [r["created_at"] for r in eval_rows if r["chat_id"] == cid and r["bucket"] == bkt]
        assert len(t_dates) == 6 and len(c_dates) == 2 and len(e_dates) == 2
        assert max(t_dates) < min(c_dates)
        assert max(c_dates) < min(e_dates)


def test_export_splits_drop_low_confidence(tmp_path):
    audit_path = tmp_path / "labeled_audit.jsonl"
    rows = [
        {
            "chat_id": -1001,
            "bucket": "question_noise",
            "message_id": i + 1,
            "created_at": f"2026-10-{10 + i:02d}T12:00:00+00:00",
            "state": f"s-{i}",
            "intent": "utility" if i < 2 else "chat",
            "teacher_confidence": 0.65 if i < 2 else 0.90,
        }
        for i in range(12)
    ]
    write_jsonl(audit_path, rows)

    args = argparse.Namespace(
        out_dir=str(tmp_path),
        min_teacher_confidence=0.75,
        drop_low_confidence=True,
        train_ratio=0.60,
        cal_ratio=0.20,
    )
    export_splits(args)

    review_rows = load_jsonl(tmp_path / "low_confidence_review.jsonl")
    train_rows = load_jsonl(tmp_path / "train.jsonl")
    cal_rows = load_jsonl(tmp_path / "cal.jsonl")
    eval_rows = load_jsonl(tmp_path / "eval.jsonl")
    assert len(review_rows) == 2
    assert len(train_rows) + len(cal_rows) + len(eval_rows) == 10
    assert all(r["expected"]["intent"] == "chat" for r in train_rows + cal_rows + eval_rows)


@pytest.mark.asyncio
async def test_fetch_bot_usernames_uses_chats_and_users_pk(monkeypatch):
    from unittest.mock import AsyncMock, MagicMock

    from scripts.vega_dataset_sampler import _fetch_bot_usernames

    chat_res = MagicMock()
    chat_res.scalars.return_value.all.return_value = [1001]
    user_res = MagicMock()
    user_res.all.return_value = [
        ("Alpha_Bot", ["Old_Alpha_Bot"]),
        ("Beta_Bot", []),
    ]
    session = AsyncMock()
    session.execute = AsyncMock(side_effect=[chat_res, user_res])

    monkeypatch.setattr(
        "scripts.vega_dataset_sampler.settings",
        MagicMock(get_bot_tokens=lambda: ["1002:secret_tok"]),
    )

    usernames = await _fetch_bot_usernames(session)
    assert usernames == {"alpha_bot", "old_alpha_bot", "beta_bot"}
    assert session.execute.await_count == 2
    # 确认两条查询只涉及 chats 和 users，不扫描 messages 表
    sql_0 = str(session.execute.call_args_list[0].args[0])
    sql_1 = str(session.execute.call_args_list[1].args[0])
    assert "FROM chats" in sql_0 and "messages" not in sql_0
    assert "FROM users" in sql_1 and "messages" not in sql_1

