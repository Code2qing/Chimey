import sys
from unittest.mock import AsyncMock, MagicMock

import pytest
import redis.asyncio.connection as redis_conn

import src.db.redis as db_redis
from tests._isolation import (
    FallbackSessionFactoryProxy,
    build_empty_db_session,
    patch_db_references,
)

_ORIG_GET_REDIS_CLIENT = db_redis.get_redis_client
_ORIG_CREATE_REDIS_CLIENT = db_redis.create_redis_client
_fallback_redis: "FakeRedis | None" = None
_fallback_session_factory: "FakeSessionFactory | None" = None


def _get_fallback_session_factory() -> "FakeSessionFactory":
    """获取当前测试隔离态下的离线 FakeSessionFactory 实例。"""
    global _fallback_session_factory
    if _fallback_session_factory is None:
        _fallback_session_factory = FakeSessionFactory(build_empty_db_session())
    return _fallback_session_factory


_FALLBACK_SESSION_FACTORY_PROXY = FallbackSessionFactoryProxy(_get_fallback_session_factory)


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
        self.lists = {}
        self._group_acked = set()  # {(group_name, stream_key, msg_id)} 已 ack 的消息
        self._group_delivered = set()  # {(group_name, stream_key, msg_id)} 已投递给消费组的消息
        self._group_start_idx = {}  # {(group_name, stream_key): start_index}

    async def get(self, key: str):
        val = self.data.get(key)
        if isinstance(val, str):
            return val.encode()
        return val

    async def set(self, key: str, value: str, ex=None, nx=False):
        if ex is not None and ex <= 0:
            import redis.asyncio as aioredis

            raise aioredis.ResponseError("invalid expire time in 'set' command")
        if nx and key in self.data:
            return False
        self.data[key] = value
        if ex is not None:
            self.ttls[key] = ex
        return True

    async def exists(self, key: str) -> int:
        return int(
            key in self.data
            or key in self.sorted_sets
            or key in self.streams
            or key in self.lists
        )

    async def incr(self, key: str) -> int:
        val = int(self.data.get(key, 0)) + 1
        self.data[key] = str(val)
        return val

    async def expire(self, key: str, ttl: int) -> bool:
        # 记录 TTL（set(ex=...) 同款语义）；不做惰性过期——不少测试依赖
        # 键在设置 ex 后仍可读，真实过期语义由调用方显式 delete 模拟。
        self.ttls[key] = ttl
        return True

    async def delete(self, *keys):
        count = 0
        for k in keys:
            removed = False
            for store in (self.data, self.sorted_sets, self.streams, self.lists):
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
        import redis.asyncio as aioredis

        if stream_key not in self.streams:
            if not mkstream:
                raise aioredis.ResponseError("ERR The XGROUP subcommand requires the key to exist.")
            self.streams[stream_key] = []
        key = (group_name, stream_key)
        if key in self._group_start_idx:
            raise aioredis.ResponseError("BUSYGROUP Consumer Group name already exists")
        self._group_start_idx[key] = len(self.streams.get(stream_key, [])) if id == "$" else 0
        return True

    async def xreadgroup(self, groupname: str, consumername: str, streams: dict, count=100, block=1000):
        import redis.asyncio as aioredis

        res = []
        for stream_key, stream_id in streams.items():
            key = (groupname, stream_key)
            if key not in self._group_start_idx:
                raise aioredis.ResponseError(
                    f"NOGROUP No such key '{stream_key}' or consumer group '{groupname}'"
                )
            messages = self.streams.get(stream_key, [])
            start_idx = self._group_start_idx[key]
            selected = []
            for mid, fields in messages[start_idx:]:
                msg_key = (groupname, stream_key, mid)
                if msg_key in self._group_acked:
                    continue
                if stream_id == ">":
                    if msg_key in self._group_delivered:
                        continue
                    self._group_delivered.add(msg_key)
                    selected.append((mid, fields))
                elif msg_key in self._group_delivered:
                    selected.append((mid, fields))
                if len(selected) >= count:
                    break
            if selected or stream_id != ">":
                res.append((stream_key, selected))
        return res

    async def xack(self, stream_key: str, group_name: str, *msg_ids):
        for mid in msg_ids:
            self._group_acked.add((group_name, stream_key, mid))
        return len(msg_ids)

    async def lpush(self, key: str, *values):
        lst = self.lists.setdefault(key, [])
        for v in values:
            lst.insert(0, v)
        return len(lst)

    async def ltrim(self, key: str, start: int, stop: int):
        lst = self.lists.get(key)
        if lst is None:
            return True
        if stop < 0:
            stop = len(lst) + stop
        if start < 0:
            start = max(0, len(lst) + start)
        self.lists[key] = lst[start : stop + 1] if stop >= start else []
        return True

    async def lrange(self, key: str, start: int, stop: int):
        lst = self.lists.get(key, [])
        if stop < 0:
            stop = len(lst) + stop
        if start < 0:
            start = max(0, len(lst) + start)
        return [
            item.encode() if isinstance(item, str) else item
            for item in (lst[start : stop + 1] if stop >= start else [])
        ]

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
        if "tg-user-rate-allow" in script:
            key, now, window, limit, member = args[0], float(args[1]), float(args[2]), int(args[3]), args[4]
            zset = self.sorted_sets.setdefault(key, {})
            for m, s in list(zset.items()):
                if s <= now - window:
                    del zset[m]
            if len(zset) < limit:
                zset[member] = now
                return 1
            return 0
        if "unpack(task_ids)" in script:
            # LUA_POP_DUE_TASKS（src/services/proactive/state.py）：按 score 取
            # 已到期任务并原子删除，返回任务 id 列表（按 score 升序）。
            queue_key, now_ts, limit = args[0], float(args[1]), int(args[2])
            zset = self.sorted_sets.get(queue_key, {})
            due = sorted(
                (score, member) for member, score in zset.items() if score <= now_ts
            )[:limit]
            for _score, member in due:
                del zset[member]
            return [member for _score, member in due]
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
        # 未识别的 Lua 脚本直接抛错（fail-loud）：静默走兜底分支会返回
        # 错误结果而不报错，曾让 pop_due_tasks 到期任务恒返回 []。
        raise ValueError(f"FakeRedis.eval: 未识别的 Lua 脚本（前 80 字符）: {script[:80]!r}")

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

    async def zrangebyscore(self, key: str, min="-inf", max="+inf", *args, **kwargs):
        # 真实 ZSET 语义：按 score 升序返回区间内成员（str）；支持位置参数、
        # min=/max= 关键字与 LIMIT offset count。
        offset, count = 0, -1
        if "min" in kwargs:
            min = kwargs["min"]
        if "max" in kwargs:
            max = kwargs["max"]
        rest = list(args)
        if rest and rest[0] == "LIMIT":
            offset, count = int(rest[1]), int(rest[2])
        elif len(rest) >= 2:
            min, max = rest[0], rest[1]

        def _score(v) -> float:
            if isinstance(v, str):
                if v == "-inf":
                    return float("-inf")
                if v == "+inf":
                    return float("inf")
                return float(v)
            return float(v)

        lo, hi = _score(min), _score(max)
        ordered = sorted(
            (score, member) for member, score in self.sorted_sets.get(key, {}).items()
        )
        members = [member for score, member in ordered if lo <= score <= hi]
        if count >= 0:
            members = members[offset : offset + count]
        elif offset:
            members = members[offset:]
        return members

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
    """模拟 AsyncSession / async_sessionmaker.begin() 的异步上下文管理器。

    每次进入都返回一个独立的 session 对象（读/写不再共用同一对象），
    退出即记一次 close；写事务干净退出记 commit、带异常退出记 rollback。
    """

    def __init__(self, factory: "FakeSessionFactory", *, is_write: bool) -> None:
        self._factory = factory
        self._is_write = is_write
        self.session = factory._new_session(is_write=is_write)

    async def __aenter__(self) -> MagicMock:
        return self.session

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        self._factory.close_count += 1
        self._factory.closed_sessions.append(self.session)
        if not self._is_write:
            return
        if exc_type is not None:
            self._factory.rollback_count += 1
        else:
            self._factory.commit_count += 1


class FakeSessionFactory:
    """轻量 session_factory 替身：跟踪只读会话与 begin() 写事务提交/回滚次数。

    每次 __call__/begin() 返回不同的 session 对象（S3：读/写会话隔离在
    mock 层可证伪）；若构造时传入原型 session，新对象以 MagicMock(wraps=原型)
    包装它——对象身份不同，但原型上配置的行为（如 execute 的 side_effect
    列表）与调用计数仍被共享消费，且同步方法（如 add）保持同步、异步方法
    （如 execute/close）保持可 await。factory.session 保留为该原型，仅供
    兼容读取，不再是实际发出的会话对象。
    """

    def __init__(self, session: AsyncMock | MagicMock | None = None) -> None:
        self.session: AsyncMock | MagicMock = session if session is not None else AsyncMock()
        self.sessions: list[MagicMock] = []
        self.read_sessions: list[MagicMock] = []
        self.write_sessions: list[MagicMock] = []
        self.closed_sessions: list[MagicMock] = []
        self.read_count = 0
        self.begin_count = 0
        self.commit_count = 0
        self.rollback_count = 0
        self.close_count = 0

    def _new_session(self, *, is_write: bool) -> MagicMock:
        # 无原型时以默认 AsyncMock 为原型包装；有原型时 wraps 包装原型
        # （身份不同、行为共享、同步/异步属性原样保留）。
        new_session = MagicMock(wraps=self.session)
        self.sessions.append(new_session)
        (self.write_sessions if is_write else self.read_sessions).append(new_session)
        return new_session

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
    bot.username = "chimey_bot"
    user_mock = MagicMock()
    user_mock.id = 123456
    user_mock.username = "chimey_bot"
    bot.me.return_value = user_mock
    bot.send_message = AsyncMock(return_value=MagicMock(message_id=999))
    bot.send_chat_action = AsyncMock(return_value=True)
    return bot


@pytest.fixture(autouse=True)
def reset_global_bot_manager():
    """每个测试前后重置全局 bot_manager 与 global_config_store 单例状态，防止状态泄露污染跨模块测试"""
    from src.bot.manager import bot_manager
    from src.services.global_config import global_config_store

    bot_manager.reset()
    global_config_store.reset_cache()
    yield
    bot_manager.reset()
    global_config_store.reset_cache()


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


@pytest.fixture(scope="session", autouse=True)
def _isolate_db_session():
    """整个测试会话期间禁止真实 PostgreSQL 建连并接管默认 async_session_factory。"""
    mp = pytest.MonkeyPatch()
    patch_db_references(mp, _FALLBACK_SESSION_FACTORY_PROXY)
    yield
    mp.undo()


@pytest.fixture(autouse=True)
def isolate_db_state():
    """每个测试前后重置兜底 FakeSessionFactory，避免跨测试状态污染。"""
    global _fallback_session_factory
    _fallback_session_factory = FakeSessionFactory(build_empty_db_session())
    yield
    _fallback_session_factory = None


@pytest.fixture(autouse=True)
def isolate_redis_state():
    """每个测试前后重置兜底 FakeRedis 与全局单例引用，避免跨测试状态污染。"""
    global _fallback_redis
    _fallback_redis = FakeRedis()
    db_redis._redis_client = None
    yield
    _fallback_redis = None
    db_redis._redis_client = None
