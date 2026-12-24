"""全局运行期配置进程内写透内存缓存服务。

设计约定：
- 单进程部署：启动时通过 `global_config_store.load(session_factory)` 一次性预热全量配置至内存；
- 读路径：业务服务与 Worker 直接调用 `get_global_config()` 零 IO 同步读取不可变快照；
- 写路径：管理面板保存或恢复默认时，先通过短写事务持久化到 `system_configs`，
  提交成功后再原子重建并替换内存快照引用，实现零重启即时生效。
"""

import asyncio
import logging
from dataclasses import replace
from typing import Any

from src.db.repositories.system_config import SystemConfigRepository, system_config_repo
from src.db.session import SessionFactory
from src.services.global_config_schema import (
    GLOBAL_CONFIG_SPECS,
    ConfigSpec,
    GlobalConfigSnapshot,
    GlobalConfigValidationError,
    deserialize_config_value,
    parse_and_validate_config_input,
    serialize_config_value,
    validate_typed_config_value,
)
from src.utils.crypto import (
    SecretDecryptError,
    SecretKeyConfigError,
    decrypt_secret,
    encrypt_secret,
)

logger = logging.getLogger("chimey.global_config")


def _get_spec_or_raise(key: str) -> ConfigSpec:
    spec = GLOBAL_CONFIG_SPECS.get(key)
    if spec is None:
        raise GlobalConfigValidationError(f"未知的全局配置项：{key}")
    return spec


def _decode_db_row(spec: ConfigSpec, raw_value: str | None, is_secret: bool) -> Any:
    """解码单条 DB 记录：必要时解密敏感字段并反序列化为强类型值。"""
    plain = raw_value
    if (spec.is_secret or is_secret) and raw_value:
        plain = decrypt_secret(raw_value)
    return deserialize_config_value(spec, plain)


def _encode_for_db(spec: ConfigSpec, value: Any) -> str | None:
    """将校验后的强类型值序列化，敏感非空值使用 Fernet 对称加密。"""
    serialized = serialize_config_value(spec, value)
    if spec.is_secret and serialized:
        try:
            return encrypt_secret(serialized)
        except SecretKeyConfigError as exc:
            raise GlobalConfigValidationError(str(exc)) from exc
    return serialized


class GlobalConfigStore:
    """进程内全局运行期配置缓存管理器（写透刷新不可变快照）。"""

    def __init__(self, repo: SystemConfigRepository = system_config_repo) -> None:
        self._repo = repo
        self._snapshot: GlobalConfigSnapshot = GlobalConfigSnapshot()
        self._overridden_keys: frozenset[str] = frozenset()
        self._loaded: bool = False
        self._write_lock: asyncio.Lock = asyncio.Lock()

    def get(self) -> GlobalConfigSnapshot:
        """零 IO 同步获取当前内存中的全局配置快照。"""
        return self._snapshot

    def is_overridden(self, key: str) -> bool:
        """判断指定配置项是否存在数据库显式覆盖值。"""
        return key in self._overridden_keys

    @property
    def overridden_keys(self) -> frozenset[str]:
        return self._overridden_keys

    @property
    def is_loaded(self) -> bool:
        return self._loaded

    async def load(self, session_factory: SessionFactory) -> GlobalConfigSnapshot:
        """从数据库加载全部已持久化全局配置并原子刷新内存快照。"""
        async with self._write_lock:
            async with session_factory() as session:
                rows = await self._repo.get_all(session)

            values: dict[str, Any] = {}
            overridden: set[str] = set()
            secret_failures: list[str] = []
            for row in rows:
                spec = GLOBAL_CONFIG_SPECS.get(row.key)
                if spec is None:
                    continue
                try:
                    decoded = _decode_db_row(spec, row.value, row.is_secret)
                    values[row.key] = decoded
                    if decoded != spec.default:
                        overridden.add(row.key)
                except (SecretKeyConfigError, SecretDecryptError) as exc:
                    logger.warning("全局配置 %s 解密失败，回退至默认值：%s", row.key, exc)
                    if spec.is_secret or row.is_secret:
                        secret_failures.append(row.key)
                except GlobalConfigValidationError as exc:
                    logger.warning("全局配置 %s 校验失败，回退至默认值：%s", row.key, exc)

            self._snapshot = GlobalConfigSnapshot(**values)
            self._overridden_keys = frozenset(overridden)
            self._loaded = True
            if secret_failures:
                logger.error(
                    "全局配置预热发现 %d 个敏感凭据解密失败 (%s)，已回退默认空值；"
                    "请检查 .env 中的 LLM_CONFIG_ENCRYPTION_KEY 并在超管私聊控制台【⚙️ 全局配置】核对！",
                    len(secret_failures),
                    ", ".join(secret_failures),
                )
            logger.info("全局运行期配置内存缓存已预热（已自定义 %d 项）", len(overridden))
            return self._snapshot

    async def _write_locked(
        self,
        session_factory: SessionFactory,
        spec: ConfigSpec,
        validated: Any,
    ) -> GlobalConfigSnapshot:
        """在持有写锁前提下持久化并原子刷新内存快照；写回默认值时自动删除覆盖键保持展示整洁。"""
        if validated == spec.default:
            async with session_factory.begin() as session:
                await self._repo.delete_key(session, spec.key)
            self._snapshot = replace(self._snapshot, **{spec.key: spec.default})
            self._overridden_keys = self._overridden_keys - {spec.key}
            return self._snapshot

        db_val = _encode_for_db(spec, validated)
        async with session_factory.begin() as session:
            await self._repo.upsert_value(
                session,
                key=spec.key,
                value=db_val,
                is_secret=spec.is_secret,
            )
        self._snapshot = replace(self._snapshot, **{spec.key: validated})
        self._overridden_keys = self._overridden_keys | {spec.key}
        return self._snapshot

    async def set_raw_value(
        self,
        session_factory: SessionFactory,
        key: str,
        raw_input: str,
        *,
        locale: str | None = None,
    ) -> Any:
        """解析校验原始文本输入、落库并写透刷新内存快照，返回保存后的强类型值。"""
        spec = _get_spec_or_raise(key)
        parsed = parse_and_validate_config_input(spec, raw_input, locale=locale)
        await self.set_value(session_factory, key, parsed, locale=locale)
        return parsed

    async def set_value(
        self,
        session_factory: SessionFactory,
        key: str,
        value: Any,
        *,
        locale: str | None = None,
    ) -> GlobalConfigSnapshot:
        """将已校验的强类型值落库，并在事务提交后原子刷新内存快照。"""
        spec = _get_spec_or_raise(key)
        validated = validate_typed_config_value(spec, value, locale=locale)
        async with self._write_lock:
            return await self._write_locked(session_factory, spec, validated)

    async def toggle_bool(self, session_factory: SessionFactory, key: str) -> bool:
        """在写锁保护下原子切换布尔型配置开关并返回新值。"""
        spec = _get_spec_or_raise(key)
        if spec.value_type != "bool":
            raise GlobalConfigValidationError(f"{spec.label}不是布尔开关项")
        async with self._write_lock:
            new_val = not bool(getattr(self._snapshot, spec.key))
            await self._write_locked(session_factory, spec, new_val)
            return new_val

    async def cycle_choice(self, session_factory: SessionFactory, key: str) -> str:
        """在写锁保护下原子循环切换枚举型配置项并返回新值。"""
        spec = _get_spec_or_raise(key)
        if spec.value_type != "choice" or not spec.choices:
            raise GlobalConfigValidationError(f"{spec.label}不是枚举选择项")
        async with self._write_lock:
            cur = getattr(self._snapshot, spec.key)
            idx = spec.choices.index(cur) if cur in spec.choices else -1
            next_val = spec.choices[(idx + 1) % len(spec.choices)]
            await self._write_locked(session_factory, spec, next_val)
            return next_val

    async def reset_value(
        self,
        session_factory: SessionFactory,
        key: str,
    ) -> GlobalConfigSnapshot:
        """删除数据库自定义覆盖值并将内存快照中的该项恢复为代码内置默认值。"""
        spec = _get_spec_or_raise(key)
        async with self._write_lock:
            async with session_factory.begin() as session:
                await self._repo.delete_key(session, spec.key)
            self._snapshot = replace(self._snapshot, **{spec.key: spec.default})
            self._overridden_keys = self._overridden_keys - {spec.key}
            return self._snapshot

    def override_for_test(self, **kwargs: Any) -> GlobalConfigSnapshot:
        """测试辅助：直接覆写内存快照字段（不访问数据库）。"""
        for k in kwargs:
            _get_spec_or_raise(k)
        self._snapshot = replace(self._snapshot, **kwargs)
        self._overridden_keys = self._overridden_keys | frozenset(kwargs.keys())
        return self._snapshot

    def reset_cache(self) -> None:
        """测试辅助：重置进程内快照为全量内置默认值。"""
        self._snapshot = GlobalConfigSnapshot()
        self._overridden_keys = frozenset()
        self._loaded = False


global_config_store = GlobalConfigStore()


def get_global_config() -> GlobalConfigSnapshot:
    """获取当前进程内存缓存中的全局运行期配置快照（零 IO 同步调用）。"""
    return global_config_store.get()
