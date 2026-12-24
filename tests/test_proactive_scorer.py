from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.llm_types import ResolvedScorerConfig
from src.services.proactive.scorer import ProactiveScorer


def _scorer_cfg(**overrides) -> ResolvedScorerConfig:
    defaults = {
        "model": "openai/deepseek-chat",
        "api_base": "https://api.deepseek.com/v1",
        "api_key": "sk-test",
    }
    defaults.update(overrides)
    return ResolvedScorerConfig(**defaults)


@pytest.mark.asyncio
async def test_proactive_scorer_utility_decision():
    scorer = ProactiveScorer()
    cfg = _scorer_cfg(
        model="openai/gpt-4o-mini",
        api_base="https://api.openai.com/v1",
        api_key="sk-test",
        reasoning_effort="low",
    )
    assert cfg.model == "openai/gpt-4o-mini"
    assert cfg.reasoning_effort == "low"

    mock_resp = MagicMock()
    mock_resp.choices = [
        MagicMock(
            message=MagicMock(
                content='```json\n{"decision": "UTILITY", "confidence": 0.92, "reason": "群友提问无人回答且具备明确答案"}\n```'
            )
        )
    ]

    with patch("src.services.proactive.scorer.llm_complete", new_callable=AsyncMock) as mock_acompletion:
        mock_acompletion.return_value = mock_resp

        decision = await scorer.evaluate(
            chat_title="Dev Group",
            timezone_str="Asia/Shanghai",
            current_time_str="2026-09-23 20:00:00",
            recent_context="[message_id: 105] [2026-09-23 19:58:00] Alice: 请问有人知道怎么解决这个问题吗？",
            candidate_track="utility",
            sub_type="utility",
            llm_config=cfg,
            target_speaker="Alice",
            target_text="请问有人知道怎么解决这个问题吗？",
            target_message_id=105,
        )

        assert decision.decision == "UTILITY"
        assert decision.confidence == 0.92
        assert decision.should_intervene is True
        # 验证透传了 reasoning_effort
        req = mock_acompletion.call_args.args[0]
        assert req.reasoning_effort == "low"
        prompt_content = req.messages[1]["content"]
        assert "[Target Message Under Evaluation]" in prompt_content
        assert "- Speaker: Alice" in prompt_content
        assert "- Message ID: 105" in prompt_content
        assert "- Content: 请问有人知道怎么解决这个问题吗？" in prompt_content


@pytest.mark.asyncio
async def test_proactive_scorer_banter_decision():
    scorer = ProactiveScorer()

    mock_resp = MagicMock()
    mock_resp.choices = [
        MagicMock(
            message=MagicMock(
                content='{"decision": "BANTER", "confidence": 0.82, "reason": "群友公开立Flag，适合幽默打脸"}'
            )
        )
    ]

    with patch("src.services.proactive.scorer.llm_complete", new_callable=AsyncMock) as mock_acompletion:
        mock_acompletion.return_value = mock_resp

        decision = await scorer.evaluate(
            chat_title="Fun Group",
            timezone_str="Asia/Shanghai",
            current_time_str="2026-09-23 20:00:00",
            recent_context="[message_id: 201] [2026-09-23 19:59:50] Bob: 我发誓再也不熬夜了！",
            candidate_track="banter",
            sub_type="hot_velocity",
            llm_config=_scorer_cfg(),
            target_speaker=None,
            target_text=None,
            target_message_id=None,
        )

        assert decision.decision == "BANTER"
        assert decision.confidence == 0.82
        # confidence 0.82 >= 0.80 即可触发
        assert decision.should_intervene is True

        req = mock_acompletion.call_args.args[0]
        system_content = req.messages[0]["content"]
        prompt_content = req.messages[1]["content"]
        assert "[Public Group Chat vs. Private Boundary]" in system_content
        assert "NOT private conversation" in system_content
        assert "Trigger meaning: Multiple group members are chatting rapidly" in prompt_content


@pytest.mark.asyncio
async def test_proactive_scorer_ky_silent_fallback():
    scorer = ProactiveScorer()

    # 模拟群友吵架或不达标场景，模型判定保持沉默
    mock_resp = MagicMock()
    mock_resp.choices = [
        MagicMock(
            message=MagicMock(
                content='{"decision": "NONE", "confidence": 0.1, "reason": "群友正在激烈争吵，触发读空气红线"}'
            )
        )
    ]

    with patch("src.services.proactive.scorer.llm_complete", new_callable=AsyncMock) as mock_acompletion:
        mock_acompletion.return_value = mock_resp

        decision = await scorer.evaluate(
            chat_title="War Group",
            timezone_str="Asia/Shanghai",
            current_time_str="2026-09-23 20:00:00",
            recent_context="[message_id: 301] A: 吵死了闭嘴\n[message_id: 302] B: 滚",
            candidate_track="banter",
            sub_type="hot_velocity",
            llm_config=_scorer_cfg(),
        )

        assert decision.decision == "NONE"
        assert decision.should_intervene is False


@pytest.mark.asyncio
async def test_proactive_scorer_hot_velocity_evaluation_modes():
    scorer = ProactiveScorer()

    # 1. 测试 hot_velocity 评估返回回复特定消息 ID
    mock_resp1 = MagicMock()
    mock_resp1.choices = [
        MagicMock(
            message=MagicMock(
                content='{"decision": "BANTER", "confidence": 0.88, "reply_to_message_id": 305, "reason": "群友高频吹水，305号消息槽点极佳"}'
            )
        )
    ]

    with patch("src.services.proactive.scorer.llm_complete", new_callable=AsyncMock) as mock_acompletion:
        mock_acompletion.return_value = mock_resp1

        decision = await scorer.evaluate(
            chat_title="Chill Group",
            timezone_str="Asia/Shanghai",
            current_time_str="2026-09-23 20:00:00",
            recent_context="[message_id: 304] A: 今天吃了5碗饭\n[message_id: 305] B: 我甚至吃了10碗",
            candidate_track="banter",
            sub_type="hot_velocity",
            llm_config=_scorer_cfg(),
            target_speaker=None,
            target_text=None,
            target_message_id=None,
        )

        assert decision.decision == "BANTER"
        assert decision.confidence == 0.88
        assert decision.should_intervene is True
        assert decision.reply_to_message_id == 305

        prompt_content = mock_acompletion.call_args.args[0].messages[1]["content"]
        # hot_velocity 直接评估整体上下文，绝不包含固定单条目标消息块
        assert "- 目标发言人：" not in prompt_content
        assert "系统初筛认为该条发言可能值得 AI 介入" not in prompt_content

    # 2. 测试 hot_velocity 评估返回不回复具体消息直接在群内发言 (reply_to_message_id=None)
    mock_resp2 = MagicMock()
    mock_resp2.choices = [
        MagicMock(
            message=MagicMock(
                content='{"decision": "BANTER", "confidence": 0.85, "reply_to_message_id": null, "reason": "群内气氛热烈，直接进行全场幽默总结"}'
            )
        )
    ]

    with patch("src.services.proactive.scorer.llm_complete", new_callable=AsyncMock) as mock_acompletion:
        mock_acompletion.return_value = mock_resp2

        decision2 = await scorer.evaluate(
            chat_title="Chill Group",
            timezone_str="Asia/Shanghai",
            current_time_str="2026-09-23 20:00:00",
            recent_context="[message_id: 304] A: 哈哈哈\n[message_id: 305] B: 冲冲冲",
            candidate_track="banter",
            sub_type="hot_velocity",
            llm_config=_scorer_cfg(),
        )

        assert decision2.decision == "BANTER"
        assert decision2.confidence == 0.85
        assert decision2.should_intervene is True
        assert decision2.reply_to_message_id is None

    # 3. 测试 reply_to_message_id 为 0 或负数时防御性转换为 None
    mock_resp3 = MagicMock()
    mock_resp3.choices = [
        MagicMock(
            message=MagicMock(
                content='{"decision": "BANTER", "confidence": 0.85, "reply_to_message_id": 0, "reason": "全场发言"}'
            )
        )
    ]

    with patch("src.services.proactive.scorer.llm_complete", new_callable=AsyncMock) as mock_acompletion:
        mock_acompletion.return_value = mock_resp3

        decision3 = await scorer.evaluate(
            chat_title="Chill Group",
            timezone_str="Asia/Shanghai",
            current_time_str="2026-09-23 20:00:00",
            recent_context="[message_id: 304] A: 哈哈哈",
            candidate_track="banter",
            sub_type="hot_velocity",
            llm_config=_scorer_cfg(),
        )

        assert decision3.reply_to_message_id is None


def test_build_scorer_messages_target_section_and_track_fallback():
    from src.services.proactive.scorer import _build_scorer_messages

    msgs_without_target = _build_scorer_messages(
        chat_title="General",
        timezone_str="Asia/Shanghai",
        current_time_str="2026-09-23 20:00:00",
        recent_context="[message_id: 1] A: hi",
        candidate_track="banter",
        sub_type="unknown_sub",
        target_speaker=None,
        target_text=None,
        target_message_id=None,
        historical_hint=None,
    )
    user_prompt = msgs_without_target[1]["content"]
    assert "- Speaker:" not in user_prompt
    assert "- Message ID:" not in user_prompt
    assert "Stage-1 flagged this message" not in user_prompt
    assert "Trigger meaning: Group trigger category: banter - unknown_sub" in user_prompt
    assert "No single target message is locked (e.g. hot_velocity)" in user_prompt
    assert "NEVER pick bot messages marked" in user_prompt
    assert "NEVER use a [reply_to: X] ID" in user_prompt
    assert 'Allowed "decision" values: "BANTER" | "NONE"' in user_prompt
    assert 'NEVER output "UTILITY"' in user_prompt

    msgs_with_target = _build_scorer_messages(
        chat_title="General",
        timezone_str="Asia/Shanghai",
        current_time_str="2026-09-23 20:00:00",
        recent_context="[message_id: 2] B: help?",
        candidate_track="utility",
        sub_type="utility",
        target_speaker="B",
        target_text="help?",
        target_message_id=2,
        historical_hint=None,
    )
    target_user_prompt = msgs_with_target[1]["content"]
    assert "[Target Message Under Evaluation]" in target_user_prompt
    assert "- Message ID: 2" in target_user_prompt
    assert "[Target Message Under Evaluation] is locked (ID=2)" in target_user_prompt
    assert "locked to 2 when intervening" in target_user_prompt
    assert 'Allowed "decision" values: "UTILITY" | "NONE"' in target_user_prompt
    assert 'NEVER output "BANTER"' in target_user_prompt


def test_build_scorer_messages_explains_gatekeeper_and_downstream_retrieval():
    from src.services.proactive.scorer import _build_scorer_messages

    msgs = _build_scorer_messages(
        chat_title="General Group",
        timezone_str="Asia/Shanghai",
        current_time_str="2026-09-23 20:00:00",
        recent_context="[message_id: 501] [2026-09-23 19:59:00] UserA: 大家之前有没有推荐过好用的本地笔记工具？",
        candidate_track="utility",
        sub_type="utility",
        target_speaker="UserA",
        target_text="大家之前有没有推荐过好用的本地笔记工具？",
        target_message_id=501,
        historical_hint=None,
    )
    system_prompt = msgs[0]["content"]
    user_prompt = msgs[1]["content"]

    assert "gatekeeper" in system_prompt
    assert "main AI Agent" in system_prompt
    assert "[Role & Downstream Capability Boundary]" in system_prompt
    assert "search full chat history, episodic memory, and the web" in system_prompt
    assert "NEVER return NONE merely because the answer does not appear in this short context window" in system_prompt
    assert "[Role & Downstream Capability Boundary]" not in user_prompt


def test_parse_scorer_decision_rejects_bool_and_strips_whitespace():
    from src.services.proactive.scorer import _parse_scorer_decision

    decision = _parse_scorer_decision(
        '{"decision": " banter ", "confidence": 0.9, "reply_to_message_id": true, "reason": "ok"}',
        usage=None,
    )
    assert decision.decision == "BANTER"
    assert decision.reply_to_message_id is None
