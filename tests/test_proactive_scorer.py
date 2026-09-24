from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.proactive.scorer import ProactiveScorer


@pytest.mark.asyncio
async def test_proactive_scorer_utility_decision():
    scorer = ProactiveScorer(
        model="openai/gpt-4o-mini",
        api_base="https://api.openai.com/v1",
        api_key="sk-test",
        reasoning_effort="low",
    )
    assert scorer.model == "openai/gpt-4o-mini"
    assert scorer.reasoning_effort == "low"

    mock_resp = MagicMock()
    mock_resp.choices = [
        MagicMock(
            message=MagicMock(
                content='```json\n{"decision": "UTILITY", "confidence": 0.92, "reason": "群友提问无人回答且具备明确答案"}\n```'
            )
        )
    ]

    with patch("litellm.acompletion", new_callable=AsyncMock) as mock_acompletion:
        mock_acompletion.return_value = mock_resp

        decision = await scorer.evaluate(
            chat_title="Dev Group",
            timezone_str="Asia/Shanghai",
            current_time_str="2026-09-23 20:00:00",
            recent_context="[message_id: 105] [2026-09-23 19:58:00] Alice: 请问有人知道怎么解决这个问题吗？",
            candidate_track="utility",
            sub_type="question",
            target_speaker="Alice",
            target_text="请问有人知道怎么解决这个问题吗？",
            target_message_id=105,
        )

        assert decision.decision == "UTILITY"
        assert decision.confidence == 0.92
        assert decision.should_intervene is True
        # 验证透传了 reasoning_effort
        assert mock_acompletion.call_args[1].get("reasoning_effort") == "low"
        prompt_content = mock_acompletion.call_args[1]["messages"][1]["content"]
        assert "【待评估的目标消息】" in prompt_content
        assert "- 目标发言人：Alice" in prompt_content
        assert "- 目标消息 ID：105" in prompt_content
        assert "- 目标消息内容：请问有人知道怎么解决这个问题吗？" in prompt_content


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

    with patch("litellm.acompletion", new_callable=AsyncMock) as mock_acompletion:
        mock_acompletion.return_value = mock_resp

        decision = await scorer.evaluate(
            chat_title="Fun Group",
            timezone_str="Asia/Shanghai",
            current_time_str="2026-09-23 20:00:00",
            recent_context="[message_id: 201] [2026-09-23 19:59:50] Bob: 我发誓再也不熬夜了！",
            candidate_track="banter",
            sub_type="flag",
            target_speaker="Bob",
            target_text="我发誓再也不熬夜了！",
            target_message_id=201,
        )

        assert decision.decision == "BANTER"
        assert decision.confidence == 0.82
        # confidence 0.82 >= 0.80 即可触发
        assert decision.should_intervene is True

        prompt_content = mock_acompletion.call_args[1]["messages"][1]["content"]
        assert "【群聊公开性与私聊边界认知】" in prompt_content
        assert "不属于私密聊天" in prompt_content
        assert "【待评估的目标消息】" in prompt_content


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

    with patch("litellm.acompletion", new_callable=AsyncMock) as mock_acompletion:
        mock_acompletion.return_value = mock_resp

        decision = await scorer.evaluate(
            chat_title="War Group",
            timezone_str="Asia/Shanghai",
            current_time_str="2026-09-23 20:00:00",
            recent_context="[message_id: 301] A: 吵死了闭嘴\n[message_id: 302] B: 滚",
            candidate_track="banter",
            sub_type="hot_velocity",
        )

        assert decision.decision == "NONE"
        assert decision.should_intervene is False
