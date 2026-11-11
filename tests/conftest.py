from unittest.mock import AsyncMock, MagicMock

import pytest


class FakeRedis:
    def __init__(self):
        self.data = {}
        self.streams = {}
        self.sorted_sets = {}
        self._acked = set()  # {(stream_key, msg_id)} 已 ack 的消息

    async def get(self, key: str):
        val = self.data.get(key)
        if isinstance(val, str):
            return val.encode()
        return val

    async def set(self, key: str, value: str, ex=None, nx=False):
        if nx and key in self.data:
            return False
        self.data[key] = value
        return True

    async def delete(self, *keys):
        count = 0
        for k in keys:
            if k in self.data:
                del self.data[k]
                count += 1
        return count

    async def xadd(self, stream_key: str, fields: dict, minid=None, approximate=True, **kwargs):
        if stream_key not in self.streams:
            self.streams[stream_key] = []
        msg_id = f"{len(self.streams[stream_key]) + 1}-0"
        self.streams[stream_key].append((msg_id, fields))
        # mock 语义：minid 按"保留最近 N 条"近似（测试不校验时间裁剪精度）
        return msg_id

    async def xgroup_create(self, stream_key: str, group_name: str, id="0", mkstream=False):
        if stream_key not in self.streams and mkstream:
            self.streams[stream_key] = []
        return True

    async def xreadgroup(self, groupname: str, consumername: str, streams: dict, count=100, block=1000):
        res = []
        for stream_key, stream_id in streams.items():
            messages = self.streams.get(stream_key, [])
            # mock 语义：" >" 读未 ack 的新消息；"0" 读未 ack 的 pending 历史
            unacked = [
                (mid, fields)
                for mid, fields in messages
                if (stream_key, mid) not in self._acked
            ]
            res.append((stream_key, unacked[:count]))
        return res

    async def xack(self, stream_key: str, group_name: str, *msg_ids):
        for mid in msg_ids:
            self._acked.add((stream_key, mid))
        return len(msg_ids)

    def pipeline(self):
        pipe = MagicMock()
        pipe.zremrangebyscore = MagicMock(return_value=pipe)
        pipe.zcard = MagicMock(return_value=pipe)
        pipe.zadd = MagicMock(return_value=pipe)
        pipe.expire = MagicMock(return_value=pipe)
        pipe.delete = MagicMock(return_value=pipe)
        pipe.set = MagicMock(return_value=pipe)
        pipe.incr = MagicMock(return_value=pipe)
        # Mock execute returning: [rem_count, current_zcard=1, add_count, expire_bool]
        pipe.execute = AsyncMock(return_value=[0, 1, 1, True])
        return pipe

    async def eval(self, script: str, numkeys: int, *args):
        # 按脚本标记分发：信号量占用 / 信号量释放 / 24h 滑动窗口（真实 ZSET 语义）
        if "tg-sem-acquire" in script:
            key, now, ttl, limit, token = args[0], float(args[1]), float(args[2]), int(args[3]), args[4]
            zset = self.sorted_sets.setdefault(key, {})
            for m, s in list(zset.items()):
                if s <= now:
                    del zset[m]
            if len(zset) < limit:
                zset[token] = now + ttl
                return 1
            return 0
        if "tg-sem-release" in script:
            key, token = args[0], args[1]
            zset = self.sorted_sets.get(key, {})
            return 1 if zset.pop(token, None) is not None else 0
        if "tg-daily-allow" in script or "tg-user-rate-allow" in script:
            key, now, window, limit, member = args[0], float(args[1]), float(args[2]), int(args[3]), args[4]
            zset = self.sorted_sets.setdefault(key, {})
            for m, s in list(zset.items()):
                if s <= now - window:
                    del zset[m]
            if len(zset) < limit:
                zset[member] = now
                return 1
            return 0
        if "tg-daily-count-reserve" in script:
            key, limit = args[0], int(args[1])
            count = int(self.data.get(key, 0)) + 1
            if count > limit:
                self.data[key] = str(count - 1)
                return 0
            self.data[key] = str(count)
            return count
        if "tg-inflight-release" in script:
            key, token = args[0], args[1]
            if self.data.get(key) == token:
                del self.data[key]
                return 1
            return 0
        # 旧二元锁释放脚本（兼容）
        if len(args) >= 2:
            key, token = args[0], args[1]
            if self.data.get(key) == token:
                del self.data[key]
                return 1
        return 0

    async def aclose(self):
        pass

    # ZSET 直调（真实语义）：供 get_flow_control_stats 等面板统计读取
    async def zadd(self, key: str, mapping: dict):
        zset = self.sorted_sets.setdefault(key, {})
        added = 0
        for member, score in mapping.items():
            if member not in zset:
                added += 1
            zset[member] = float(score)
        return added

    async def zremrangebyscore(self, key: str, min_score, max_score):
        zset = self.sorted_sets.get(key, {})
        removed = 0
        for member, score in list(zset.items()):
            if float(min_score) <= score <= float(max_score):
                del zset[member]
                removed += 1
        return removed

    async def zrem(self, key: str, *members):
        zset = self.sorted_sets.get(key, {})
        removed = 0
        for m in members:
            if m in zset:
                del zset[m]
                removed += 1
        return removed

    async def zcard(self, key: str):
        return len(self.sorted_sets.get(key, {}))


@pytest.fixture
def fake_redis():
    return FakeRedis()


@pytest.fixture
def mock_bot():
    bot = AsyncMock()
    bot.id = 123456
    bot.username = "memoflow_bot"
    user_mock = MagicMock()
    user_mock.id = 123456
    user_mock.username = "memoflow_bot"
    bot.get_me.return_value = user_mock
    bot.send_message = AsyncMock(return_value=MagicMock(message_id=999))
    bot.send_chat_action = AsyncMock(return_value=True)
    return bot


@pytest.fixture(autouse=True)
def reset_global_bot_manager():
    """每个测试前后重置全局 bot_manager 单例状态，防止状态泄露污染跨模块测试"""
    from src.bot.manager import bot_manager

    bot_manager._bots.clear()
    bot_manager._identities.clear()
    bot_manager._inactive_bot_ids.clear()
    bot_manager._default_bot_id = None
    yield
    bot_manager._bots.clear()
    bot_manager._identities.clear()
    bot_manager._inactive_bot_ids.clear()
    bot_manager._default_bot_id = None
