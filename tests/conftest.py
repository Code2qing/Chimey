import sys
from unittest.mock import AsyncMock, MagicMock

import pytest
import redis.asyncio.connection as redis_conn

import src.db.redis as db_redis

_ORIG_GET_REDIS_CLIENT = db_redis.get_redis_client
_ORIG_CREATE_REDIS_CLIENT = db_redis.create_redis_client
_fallback_redis: "FakeRedis | None" = None


class _FakePipeline:
    """按队列顺序在 FakeRedis 上回放批处理命令并收集真实返回值。"""

    def __init__(self, redis_client: "FakeRedis") -> None:
        self._redis = redis_client
        self._ops: list[tuple[str, tuple, dict]] = []

    def __getattr__(self, name: str):
        def _enqueue(*args, **kwargs):
            self._ops.append((name, args, kwargs))
            return self

        return _enqueue

    async def execute(self) -> list:
        results = []
        for name, args, kwargs in self._ops:
            results.append(await getattr(self._redis, name)(*args, **kwargs))
        self._ops.clear()
        return results


class FakeRedis:
    def __init__(self):
        self.data = {}
        self.ttls = {}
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
        if ex is not None:
            self.ttls[key] = ex
        return True

    async def exists(self, key: str) -> int:
        return int(key in self.data or key in self.sorted_sets or key in self.streams)

    async def incr(self, key: str) -> int:
        val = int(self.data.get(key, 0)) + 1
        self.data[key] = str(val)
        return val

    async def expire(self, key: str, ttl: int) -> bool:
        _ = (key, ttl)
        return True

    async def delete(self, *keys):
        count = 0
        for k in keys:
            removed = False
            for store in (self.data, self.sorted_sets, self.streams):
                if k in store:
                    del store[k]
                    removed = True
            if removed:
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
        for stream_key, _stream_id in streams.items():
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
        return _FakePipeline(self)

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


class _SessionContext:
    """模拟 AsyncSession / async_sessionmaker.begin() 的异步上下文管理器"""

    def __init__(self, factory: "FakeSessionFactory", *, is_write: bool) -> None:
        self._factory = factory
        self._is_write = is_write

    async def __aenter__(self) -> AsyncMock:
        return self._factory.session

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        if not self._is_write:
            return
        if exc_type is not None:
            self._factory.rollback_count += 1
        else:
            self._factory.commit_count += 1


class FakeSessionFactory:
    """轻量 session_factory 替身：跟踪只读会话与 begin() 写事务提交/回滚次数"""

    def __init__(self, session: AsyncMock | MagicMock | None = None) -> None:
        self.session: AsyncMock | MagicMock = session if session is not None else AsyncMock()
        self.read_count = 0
        self.begin_count = 0
        self.commit_count = 0
        self.rollback_count = 0

    def __call__(self) -> _SessionContext:
        self.read_count += 1
        return _SessionContext(self, is_write=False)

    def begin(self) -> _SessionContext:
        self.begin_count += 1
        return _SessionContext(self, is_write=True)


@pytest.fixture
def fake_redis():
    return FakeRedis()


@pytest.fixture
def fake_session_factory():
    return FakeSessionFactory()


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


def _get_fallback_redis() -> FakeRedis:
    """获取当前测试隔离态下的离线 FakeRedis 实例。"""
    global _fallback_redis
    if _fallback_redis is None:
        _fallback_redis = FakeRedis()
    return _fallback_redis


def _create_test_redis() -> FakeRedis:
    """为测试中的非单例 create_redis_client() 调用返回独立 FakeRedis。"""
    return FakeRedis()


async def _forbid_real_redis_connect(self, *args, **kwargs):
    host = getattr(self, "host", "?")
    port = getattr(self, "port", "?")
    raise AssertionError(
        f"测试期间禁止连接真实 Redis ({host}:{port})，请注入 fake_redis 或 Mock"
    )


def _patch_redis_references(mp: pytest.MonkeyPatch) -> None:
    """屏蔽测试期真实 Redis 连接并将 src.db.redis 及已导入别名的模块切换到替身。"""
    mp.setattr(redis_conn.AbstractConnection, "connect", _forbid_real_redis_connect)
    mp.setattr(db_redis, "get_redis_client", _get_fallback_redis)
    mp.setattr(db_redis, "create_redis_client", _create_test_redis)
    for mod in list(sys.modules.values()):
        mod_name = getattr(mod, "__name__", "")
        mod_dict = getattr(mod, "__dict__", None)
        if not mod_name.startswith(("src.", "tests.")) or not isinstance(mod_dict, dict):
            continue
        if mod_dict.get("get_redis_client") is _ORIG_GET_REDIS_CLIENT:
            mp.setattr(mod, "get_redis_client", _get_fallback_redis)
        if mod_dict.get("create_redis_client") is _ORIG_CREATE_REDIS_CLIENT:
            mp.setattr(mod, "create_redis_client", _create_test_redis)


@pytest.fixture(scope="session", autouse=True)
def _isolate_redis_session():
    """整个测试会话期间禁止真实 Redis 建连并接管默认工厂函数。"""
    mp = pytest.MonkeyPatch()
    _patch_redis_references(mp)
    yield
    mp.undo()


@pytest.fixture(autouse=True)
def isolate_redis_state():
    """每个测试前后重置兜底 FakeRedis 与全局单例引用，避免跨测试状态污染。"""
    global _fallback_redis
    _fallback_redis = FakeRedis()
    db_redis._redis_client = None
    yield
    _fallback_redis = None
    db_redis._redis_client = None
