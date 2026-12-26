import re
from collections.abc import Iterable
from typing import Any

from sqlalchemy import exists, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.models import Message, User
from src.db.repositories.base import BaseRepository

_NEWLINE_RE = re.compile(r"[\r\n]+")


def _normalize_alias_token(value: Any) -> str:
    """将单条昵称或用户名归一化为单行小写检索词项。"""
    if not isinstance(value, str):
        return ""
    return _NEWLINE_RE.sub(" ", value).strip().lower()


def build_alias_search_text(
    current_full_name: str | None,
    current_username: str | None,
    historical_names: Iterable[str] = (),
    historical_usernames: Iterable[str] = (),
) -> str:
    """构建 users.alias_search_text（去重排序、小写、以换行符分隔，供 pg_bigm LIKE 检索）。"""
    tokens: set[str] = set()
    for candidate in (current_full_name, current_username, *historical_names, *historical_usernames):
        norm = _normalize_alias_token(candidate)
        if norm:
            tokens.add(norm)
    return "\n".join(sorted(tokens))


def _escape_bigm_like_pattern(keyword: str) -> str:
    """转义 LIKE 通配符并转小写，严格匹配 pg_bigm (alias_search_text gin_bigm_ops) 索引。"""
    normalized = _normalize_alias_token(keyword)
    escaped = normalized.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _merge_unique_values(existing: Iterable[str], incoming: Iterable[str]) -> list[str]:
    """保序去重合并历史名称/用户名列表。"""
    merged: list[str] = []
    seen: set[str] = set()
    for val in (*existing, *incoming):
        if isinstance(val, str) and val and val not in seen:
            seen.add(val)
            merged.append(val)
    return merged


def _aggregate_incoming_users(user_records: list[dict[str, Any]]) -> dict[int, dict[str, Any]]:
    """按 user_id 聚合单批用户记录，保留批内出现的所有历史昵称与用户名，不因批内改名丢失别名。"""
    incoming_map: dict[int, dict[str, Any]] = {}
    for r in user_records:
        uid = int(r["user_id"])
        full_name = r["full_name"]
        username = r.get("username") or None
        extra_names = r.get("historical_names") or ()
        extra_usernames = r.get("historical_usernames") or ()

        entry = incoming_map.get(uid)
        if entry is None:
            entry = {
                "user_id": uid,
                "full_name": full_name,
                "username": username,
                "names": [],
                "usernames": [],
            }
            incoming_map[uid] = entry
        else:
            entry["full_name"] = full_name
            entry["username"] = username

        entry["names"] = _merge_unique_values(
            entry["names"], (*extra_names, *([full_name] if full_name else ()))
        )
        entry["usernames"] = _merge_unique_values(
            entry["usernames"], (*extra_usernames, *([username] if username else ()))
        )
    return incoming_map


class UserRepository(BaseRepository[User]):
    """用户档案与历史别名池仓储（解决 TG 用户频繁更名痛点）"""

    def __init__(self):
        super().__init__(User)

    async def get_user(self, session: AsyncSession, user_id: int) -> User | None:
        return await session.get(User, user_id)

    @staticmethod
    def _build_upsert_rows(
        incoming_map: dict[int, dict[str, Any]],
        existing_users: dict[int, User],
        *,
        update_current: bool,
    ) -> list[dict[str, Any]]:
        """整合新旧用户信息，跳过无变化行以消除稳态写放大。"""
        upsert_rows: list[dict[str, Any]] = []
        for uid, info in incoming_map.items():
            fn = info["full_name"]
            un = info["username"]
            batch_names: list[str] = info["names"]
            batch_usernames: list[str] = info["usernames"]

            if uid not in existing_users:
                alias_text = build_alias_search_text(fn, un, batch_names, batch_usernames)
                upsert_rows.append(
                    {
                        "user_id": uid,
                        "current_full_name": fn,
                        "current_username": un,
                        "historical_names": batch_names,
                        "historical_usernames": batch_usernames,
                        "alias_search_text": alias_text,
                    }
                )
                continue

            existing = existing_users[uid]
            old_names = list(existing.historical_names or [])
            old_usernames = list(existing.historical_usernames or [])
            hist_names = _merge_unique_values(old_names, batch_names)
            hist_usernames = _merge_unique_values(old_usernames, batch_usernames)

            next_fn = fn if update_current else existing.current_full_name
            next_un = un if update_current else existing.current_username
            alias_text = build_alias_search_text(next_fn, next_un, hist_names, hist_usernames)

            existing_alias = getattr(existing, "alias_search_text", "") or ""
            if (
                next_fn == existing.current_full_name
                and next_un == existing.current_username
                and hist_names == old_names
                and hist_usernames == old_usernames
                and alias_text == existing_alias
            ):
                continue

            upsert_rows.append(
                {
                    "user_id": uid,
                    "current_full_name": next_fn,
                    "current_username": next_un,
                    "historical_names": hist_names,
                    "historical_usernames": hist_usernames,
                    "alias_search_text": alias_text,
                }
            )
        return upsert_rows

    async def upsert_users_batch(
        self,
        session: AsyncSession,
        user_records: list[dict[str, Any]],
        *,
        update_current: bool = True,
    ) -> None:
        """批量维护用户档案，自动识别新旧姓名与用户名并增量合并进别名池与 alias_search_text。

        当 ``update_current=False``（如历史 JSON 离线导入）时，已存在用户仅向历史别名池
        增量追加，不覆写其 ``current_full_name`` 与 ``current_username``。
        """
        if not user_records:
            return

        incoming_map = _aggregate_incoming_users(user_records)
        uids = list(incoming_map.keys())
        stmt = select(User).where(User.user_id.in_(uids))
        res = await session.execute(stmt)
        existing_users = {u.user_id: u for u in res.scalars().all()}

        upsert_rows = self._build_upsert_rows(
            incoming_map, existing_users, update_current=update_current
        )
        if not upsert_rows:
            return

        stmt_upsert = insert(User).values(upsert_rows)
        update_set: dict[str, Any] = {
            "historical_names": stmt_upsert.excluded.historical_names,
            "historical_usernames": stmt_upsert.excluded.historical_usernames,
            "alias_search_text": stmt_upsert.excluded.alias_search_text,
            "updated_at": func.now(),
        }
        if update_current:
            update_set["current_full_name"] = stmt_upsert.excluded.current_full_name
            update_set["current_username"] = stmt_upsert.excluded.current_username

        stmt_upsert = stmt_upsert.on_conflict_do_update(
            index_elements=["user_id"],
            set_=update_set,
        )
        await session.execute(stmt_upsert)

    async def resolve_user_by_name(
        self,
        session: AsyncSession,
        speaker_name: str,
        *,
        chat_id: int | None = None,
    ) -> list[User]:
        """根据输入的发言人昵称或用户名，通过 pg_bigm 索引从现名与历史别名中对齐不可变 User 列表。

        当传入 chat_id 时，限定仅匹配在该群组发过言的用户，防止跨群泄露用户元数据。
        """
        clean_name = speaker_name.lstrip("@").strip()
        if not _normalize_alias_token(clean_name):
            return []

        pattern = _escape_bigm_like_pattern(clean_name)
        stmt = select(User).where(User.alias_search_text.like(pattern))
        if chat_id is not None:
            stmt = stmt.where(
                exists(
                    select(1).where(
                        Message.chat_id == chat_id,
                        Message.user_id == User.user_id,
                    )
                )
            )
        res = await session.execute(stmt)
        return list(res.scalars().all())
