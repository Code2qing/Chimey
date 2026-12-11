from unittest.mock import AsyncMock

import pytest

from src.services.proactive.radar import ProactiveRadar
from src.services.proactive.system_one import SystemOneDecision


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

    # 5. 合格消息放行（含刚好 100 字边界及前后空白剥离）
    assert radar.is_eligible_message("请问这个怎么解决？", is_bot=False, is_invocation=False)
    assert radar.is_eligible_message("测" * 100, is_bot=False)
    assert radar.is_eligible_message("  " + "测" * 100 + "  ", is_bot=False)

    # 6. 过滤超长文本（默认上限 100）
    assert not radar.is_eligible_message("测" * 101, is_bot=False)

    # 7. max_text_length <= 0 时关闭长度限制
    assert ProactiveRadar(mock_state, max_text_length=0).is_eligible_message("测" * 500, is_bot=False)
    assert ProactiveRadar(mock_state, max_text_length=-1).is_eligible_message("测" * 500, is_bot=False)


def test_radar_stream_message_eligibility(mock_state):
    radar = ProactiveRadar(mock_state)

    base = {
        "is_bot": "0",
        "is_self": "0",
        "is_invocation": "0",
        "media_type": "text",
        "media_meta": "{}",
        "text": "请问这个报错怎么排查？",
    }
    assert radar.is_eligible_stream_message(base) is True
    assert radar.is_eligible_stream_message({**base, "is_invocation": "1"}) is False
    assert radar.is_eligible_stream_message({**base, "is_bot": "1"}) is False
    assert radar.is_eligible_stream_message({**base, "is_self": "1"}) is False
    assert radar.is_eligible_stream_message({**base, "media_type": "sticker", "text": "[贴纸: 😂]"}) is False
    assert radar.is_eligible_stream_message({**base, "media_type": "voice", "text": "[语音留言]"}) is False
    assert radar.is_eligible_stream_message({**base, "media_type": "photo", "text": "[图片]"}) is False
    assert (
        radar.is_eligible_stream_message({**base, "media_type": "photo", "text": "请问这张图里的报错怎么修"})
        is True
    )
    assert (
        radar.is_eligible_stream_message({**base, "media_meta": '{"forward_origin": "user"}'})
        is False
    )


@pytest.mark.asyncio
async def test_radar_utility_merged_regex_skips_system_one(mock_state):
    sys_one = AsyncMock()
    sys_one.is_configured = True
    radar = ProactiveRadar(mock_state, system_one_client=sys_one, utility_delay_seconds=60.0)

    # 1. 记忆查询命中合并正则，且不触发外部 System-One 请求
    res1 = await radar.scan(
        chat_id=1,
        message_id=101,
        user_id=11,
        text="之前聚会大家定的那个餐厅叫啥来着？",
    )
    assert res1.matched is True
    assert res1.track == "utility"
    assert res1.sub_type == "utility"
    assert res1.delay_seconds == 60.0

    # 2. 技术求助命中合并正则
    res2 = await radar.scan(
        chat_id=1,
        message_id=102,
        user_id=12,
        text="请问 Python 异步里 unclosed client session 怎么排查？",
    )
    assert res2.matched is True
    assert res2.track == "utility"
    assert res2.sub_type == "utility"
    sys_one.evaluate_utility.assert_not_awaited()


@pytest.mark.asyncio
async def test_radar_system_one_fallback_when_regex_misses(mock_state):
    sys_one = AsyncMock()
    sys_one.is_configured = True
    sys_one.evaluate_utility.return_value = SystemOneDecision(
        matched=True, choice="utility", utility_prob=0.87
    )
    radar = ProactiveRadar(mock_state, system_one_client=sys_one, utility_delay_seconds=60.0)

    res = await radar.scan(
        chat_id=1,
        message_id=103,
        user_id=13,
        text="docker 启动一直报 permission denied 好烦",
        recent_messages=["张三: 我刚改完挂载卷权限"],
        speaker="李四",
    )
    assert res.matched is True
    assert res.track == "utility"
    assert res.sub_type == "utility"
    sys_one.evaluate_utility.assert_awaited_once_with(
        speaker="李四",
        text="docker 启动一直报 permission denied 好烦",
        recent_messages=["张三: 我刚改完挂载卷权限"],
    )

    # System-One 判定为普通闲聊且热度不足 -> 不触发
    sys_one.evaluate_utility.return_value = SystemOneDecision(
        matched=False, choice="chat", utility_prob=0.12
    )
    res_chat = await radar.scan(
        chat_id=1,
        message_id=104,
        user_id=14,
        text="今天中午去吃了拉面，味道还行。",
    )
    assert res_chat.matched is False


@pytest.mark.asyncio
async def test_radar_banter_hot_velocity_only(mock_state):
    sys_one = AsyncMock()
    sys_one.is_configured = False
    radar = ProactiveRadar(
        mock_state,
        system_one_client=sys_one,
        banter_delay_seconds=10.0,
        velocity_msg_threshold=8,
        velocity_user_threshold=3,
    )

    # 1. 原 Flag / 极端断言在非热聊时不触发
    res1 = await radar.scan(
        chat_id=1,
        message_id=201,
        user_id=21,
        text="我发誓从今天起再也不熬夜打游戏了！",
    )
    assert res1.matched is False

    res2 = await radar.scan(
        chat_id=1,
        message_id=202,
        user_id=22,
        text="这游戏首发必冲，谁买谁是大聪明。",
    )
    assert res2.matched is False

    # 2. 热度突增触发 (模拟 2 分钟内 10 条消息 / 4 人参与)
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
    assert res3.delay_seconds == 10.0


@pytest.mark.asyncio
async def test_radar_mode_and_track_filtering(mock_state):
    sys_one = AsyncMock()
    sys_one.is_configured = True
    sys_one.evaluate_utility.return_value = None
    radar = ProactiveRadar(mock_state, system_one_client=sys_one)

    # utility_only 模式下不触发 hot_velocity
    mock_state.get_recent_velocity_stats.return_value = (22, 5)
    res = await radar.scan(
        chat_id=1,
        message_id=301,
        user_id=31,
        text="大家今天都在摸鱼吹水啊",
        proactive_mode="utility_only",
    )
    assert res.matched is False

    # banter_only 或 allow_utility=False 时不触发正则和 System-One
    sys_one.evaluate_utility.reset_mock()
    res2 = await radar.scan(
        chat_id=1,
        message_id=302,
        user_id=32,
        text="之前张三推荐的书叫啥来着？",
        proactive_mode="banter_only",
    )
    assert res2.matched is True
    assert res2.track == "banter"
    assert res2.sub_type == "hot_velocity"
    sys_one.evaluate_utility.assert_not_awaited()

    res3 = await radar.scan(
        chat_id=1,
        message_id=303,
        user_id=33,
        text="请问怎么配置 nginx",
        allow_utility=False,
        allow_banter=False,
    )
    assert res3.matched is False
    sys_one.evaluate_utility.assert_not_awaited()


@pytest.mark.asyncio
async def test_radar_custom_utility_regex_override(mock_state):
    custom_utility = r"哪位大佬会|求解惑"
    radar = ProactiveRadar(
        mock_state,
        utility_keywords_regex=custom_utility,
        velocity_msg_threshold=20,
        velocity_user_threshold=5,
    )
    assert radar.velocity_msg_threshold == 20
    assert radar.velocity_user_threshold == 5

    res = await radar.scan(
        chat_id=1,
        message_id=401,
        user_id=41,
        text="哪位大佬会配这个反向代理？",
    )
    assert res.matched is True
    assert res.track == "utility"
    assert res.sub_type == "utility"
