from typing import Any

from sqlalchemy import Text, cast, exists, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.models import Message, User
from src.db.repositories.base import BaseRepository


class UserRepository(BaseRepository[User]):
    """用户档案与历史别名池仓储（解决 TG 用户频繁更名痛点）"""

    def __init__(self):
        super().__init__(User)

    async def get_user(self, session: AsyncSession, user_id: int) -> User | None:
        return await session.get(User, user_id)

    async def upsert_users_batch(
        self,
        session: AsyncSession,
        user_records: list[dict[str, Any]],
    ) -> None:
        """批量维护用户档案，自动识别新旧姓名与用户名并增量合并进别名池"""
        if not user_records:
            return

        # 1. 内存中去重并整合本批次信息
        incoming_map: dict[int, dict[str, Any]] = {}
        for r in user_records:
            uid = int(r["user_id"])
            full_name = r["full_name"]
            username = r.get("username") or None
            incoming_map[uid] = {
                "user_id": uid,
                "full_name": full_name,
                "username": username,
            }

        # 2. 查询已存在用户的历史记录
        uids = list(incoming_map.keys())
        stmt = select(User).where(User.user_id.in_(uids))
        res = await session.execute(stmt)
        existing_users = {u.user_id: u for u in res.scalars().all()}

        # 3. 准备批量 upsert 数据
        upsert_rows: list[dict[str, Any]] = []
        for uid, info in incoming_map.items():
            fn = info["full_name"]
            un = info["username"]
            if uid in existing_users:
                existing = existing_users[uid]
                # 合并历史别名
                hist_names = list(existing.historical_names or [])
                if fn and fn not in hist_names:
                    hist_names.append(fn)

                hist_usernames = list(existing.historical_usernames or [])
                if un and un not in hist_usernames:
                    hist_usernames.append(un)

                upsert_rows.append({
                    "user_id": uid,
                    "current_full_name": fn,
                    "current_username": un,
                    "historical_names": hist_names,
                    "historical_usernames": hist_usernames,
                })
            else:
                upsert_rows.append({
                    "user_id": uid,
                    "current_full_name": fn,
                    "current_username": un,
                    "historical_names": [fn] if fn else [],
                    "historical_usernames": [un] if un else [],
                })

        if not upsert_rows:
            return

        stmt_upsert = insert(User).values(upsert_rows)
        stmt_upsert = stmt_upsert.on_conflict_do_update(
            index_elements=["user_id"],
            set_={
                "current_full_name": stmt_upsert.excluded.current_full_name,
                "current_username": stmt_upsert.excluded.current_username,
                "historical_names": stmt_upsert.excluded.historical_names,
                "historical_usernames": stmt_upsert.excluded.historical_usernames,
            },
        )
        await session.execute(stmt_upsert)

    async def resolve_user_by_name(
        self,
        session: AsyncSession,
        speaker_name: str,
        *,
        chat_id: int | None = None,
    ) -> list[User]:
        """根据输入的发言人昵称或用户名，从当前名称与历史曾用名中检索对齐出的不可变 User 实体列表。

        当传入 chat_id 时，限定仅匹配在该群组发过言的用户，防止跨群泄露用户元数据。
        """
        clean_name = speaker_name.lstrip("@").strip()
        if not clean_name:
            return []

        escaped = clean_name.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        pattern = f"%{escaped}%"
        stmt = select(User).where(
            or_(
                User.current_full_name.ilike(pattern, escape="\\"),
                User.current_username.ilike(pattern, escape="\\"),
                cast(User.historical_names, Text).ilike(pattern, escape="\\"),
                cast(User.historical_usernames, Text).ilike(pattern, escape="\\"),
            )
        )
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
