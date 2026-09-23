from unittest.mock import AsyncMock

import pytest

from src.services.proactive.radar import ProactiveRadar


@pytest.fixture
def mock_state():
    state = AsyncMock()
    # 默认热度正常
    state.get_recent_velocity_stats.return_value = (2, 2)
    return state


@pytest.mark.asyncio
async def test_radar_message_eligibility(mock_state):
    radar = ProactiveRadar(mock_state)

    # 1. 过滤指令
    assert not radar.is_eligible_message("/ask 怎么样", is_bot=False)
    assert not radar.is_eligible_message("/start", is_bot=False)

    # 2. 过滤过短文本
    assert not radar.is_eligible_message("哈", is_bot=False)
    assert not radar.is_eligible_message("1", is_bot=False)
    assert not radar.is_eligible_message("+1", is_bot=False)

    # 3. 过滤 Bot 消息
    assert not radar.is_eligible_message("请问这个怎么解决？", is_bot=True)

    # 4. 过滤显式艾特调用的消息
    assert not radar.is_eligible_message("请问这个怎么解决？", is_bot=False, is_invocation=True)

    # 5. 合格消息放行
    assert radar.is_eligible_message("请问这个怎么解决？", is_bot=False, is_invocation=False)


@pytest.mark.asyncio
async def test_radar_track_a_memory_and_question(mock_state):
    radar = ProactiveRadar(mock_state, utility_delay_seconds=60.0)

    # 1. 记忆触发
    res1 = await radar.scan(
        chat_id=1,
        message_id=101,
        user_id=11,
        text="之前聚会大家定的那个餐厅叫啥来着？",
    )
    assert res1.matched is True
    assert res1.track == "utility"
    assert res1.sub_type == "memory"
    assert res1.delay_seconds == 60.0

    # 2. 技术求助疑问句触发
    res2 = await radar.scan(
        chat_id=1,
        message_id=102,
        user_id=12,
        text="请问 Python 异步里 unclosed client session 怎么排查？",
    )
    assert res2.matched is True
    assert res2.track == "utility"
    assert res2.sub_type == "question"

    # 3. 普通非求助闲聊不触发
    res3 = await radar.scan(
        chat_id=1,
        message_id=103,
        user_id=13,
        text="今天中午去吃了拉面，味道还行。",
    )
    assert res3.matched is False


@pytest.mark.asyncio
async def test_radar_track_b_flag_and_velocity(mock_state):
    radar = ProactiveRadar(
        mock_state,
        banter_delay_seconds=10.0,
        velocity_msg_threshold=8,
        velocity_user_threshold=3,
    )

    # 1. Flag 触发
    res1 = await radar.scan(
        chat_id=1,
        message_id=201,
        user_id=21,
        text="我发誓从今天起再也不熬夜打游戏了！",
    )
    assert res1.matched is True
    assert res1.track == "banter"
    assert res1.sub_type == "flag"
    assert res1.delay_seconds == 10.0

    # 2. 极端断言触发
    res2 = await radar.scan(
        chat_id=1,
        message_id=202,
        user_id=22,
        text="这游戏首发必冲，谁买谁是大聪明。",
    )
    assert res2.matched is True
    assert res2.track == "banter"
    assert res2.sub_type == "assertion"

    # 3. 热度突增触发 (模拟 2 分钟内 10 条消息 / 4 人参与)
    mock_state.get_recent_velocity_stats.return_value = (10, 4)
    res3 = await radar.scan(
        chat_id=1,
        message_id=203,
        user_id=23,
        text="哈哈哈哈绝了，今天真的太离谱了",
    )
    assert res3.matched is True
    assert res3.track == "banter"
    assert res3.sub_type == "hot_velocity"


@pytest.mark.asyncio
async def test_radar_mode_filtering(mock_state):
    radar = ProactiveRadar(mock_state)

    # 在 utility_only 模式下，Flag 即使匹配也忽略
    res = await radar.scan(
        chat_id=1,
        message_id=301,
        user_id=31,
        text="我发誓从今天起再也不熬夜了！",
        proactive_mode="utility_only",
    )
    assert res.matched is False

    # 在 banter_only 模式下，记忆疑问忽略
    res2 = await radar.scan(
        chat_id=1,
        message_id=302,
        user_id=32,
        text="之前张三推荐的书叫啥来着？",
        proactive_mode="banter_only",
    )
    assert res2.matched is False


@pytest.mark.asyncio
async def test_radar_custom_regex_override(mock_state):
    # 测试自定义配置覆盖
    custom_flag = r"立个大志向|打包票"
    radar = ProactiveRadar(
        mock_state,
        flag_regex=custom_flag,
        velocity_msg_threshold=20,
        velocity_user_threshold=5,
    )
    assert radar.velocity_msg_threshold == 20
    assert radar.velocity_user_threshold == 5

    res = await radar.scan(
        chat_id=1,
        message_id=401,
        user_id=41,
        text="我敢打包票这次绝对稳！",
    )
    assert res.matched is True
    assert res.track == "banter"
    assert res.sub_type == "flag"
