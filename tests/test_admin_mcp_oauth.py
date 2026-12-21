"""单元测试：Telegram 超管控制台「🔐 MCP 授权」会话查看、单个注销与一键全部下线。"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.dialects import postgresql

from src.bot.handlers.admin.keyboards import _build_root_keyboard, _render_root_text
from src.bot.handlers.admin.mcp_oauth import (
    _build_oauth_sessions_keyboard,
    _render_oauth_sessions_text,
    cb_admin_mcp_oauth_confirm_revoke,
    cb_admin_mcp_oauth_confirm_revoke_all,
    cb_admin_mcp_oauth_list,
    cb_admin_mcp_oauth_revoke_all,
    cb_admin_mcp_oauth_revoke_family,
)
from src.db.repositories.mcp_oauth_sessions import (
    MCPOAuthSessionRepository,
    MCPOAuthSessionSummary,
)
from src.mcp.oauth_crypto import generate_random_token


class _FakeSession:
    def __init__(self) -> None:
        self.committed = False

    async def commit(self) -> None:
        self.committed = True


class _FakeSessionFactory:
    def __init__(self) -> None:
        self.last_session: _FakeSession | None = None

    @asynccontextmanager
    async def __call__(self):
        self.last_session = _FakeSession()
        yield self.last_session


def _make_callback(data: str) -> SimpleNamespace:
    msg = SimpleNamespace(edit_text=AsyncMock())
    return SimpleNamespace(
        data=data,
        message=msg,
        bot=SimpleNamespace(send_message=AsyncMock()),
        from_user=SimpleNamespace(id=10001),
        answer=AsyncMock(),
    )


def _sample_sessions(count: int = 2) -> list[MCPOAuthSessionSummary]:
    now = datetime.now(UTC)
    return [
        MCPOAuthSessionSummary(
            family_id=generate_random_token(24),
            client_id=f"client-{i}",
            client_name=f"Claude Client {i}" if i % 2 == 0 else None,
            created_at=now - timedelta(hours=i + 1),
            last_activity_at=now - timedelta(minutes=i * 10),
            expires_at=now + timedelta(days=30),
            active_token_count=2,
        )
        for i in range(count)
    ]


def test_root_panel_contains_mcp_oauth_entry_and_callback_length_safe():
    kb = _build_root_keyboard()
    cbs = [btn.callback_data for row in kb.inline_keyboard for btn in row]
    assert "adm:mo:p:0" in cbs
    assert "MCP 授权" in _render_root_text()

    # 校验 7 条会话分页键盘的全部 callback_data 均满足 Telegram 64 字节硬上限
    sessions = _sample_sessions(7)
    page_kb = _build_oauth_sessions_keyboard(sessions, page=0)
    for row in page_kb.inline_keyboard:
        for btn in row:
            assert btn.callback_data is not None
            assert len(btn.callback_data.encode("utf-8")) <= 64
    all_cbs = [btn.callback_data for row in page_kb.inline_keyboard for btn in row]
    assert "adm:mo:ca" in all_cbs
    assert "adm:mo:p:1" in all_cbs

    empty_kb = _build_oauth_sessions_keyboard([], page=0)
    empty_cbs = [btn.callback_data for row in empty_kb.inline_keyboard for btn in row]
    assert "adm:mo:ca" not in empty_cbs
    assert "当前没有活跃的 MCP OAuth 授权会话" in _render_oauth_sessions_text([])


@pytest.mark.asyncio
async def test_admin_mcp_oauth_list_single_revoke_and_revoke_all():
    sessions = _sample_sessions(2)
    target_fid = sessions[0].family_id
    repo = AsyncMock(spec=MCPOAuthSessionRepository)
    repo.list_active_sessions.return_value = sessions
    repo.revoke_session_family.return_value = 2
    repo.revoke_all_active_sessions.return_value = 4

    sf = _FakeSessionFactory()
    fsm = AsyncMock()

    # 1. 打开列表
    cb_list = _make_callback("adm:mo:p:0")
    await cb_admin_mcp_oauth_list(cb_list, fsm, sf, oauth_session_repo=repo)  # type: ignore[arg-type]
    cb_list.message.edit_text.assert_awaited_once()
    rendered = cb_list.message.edit_text.await_args.args[0]
    assert "Claude Client 0" in rendered
    assert target_fid[:8] in rendered

    # 2. 单会话注销二次确认 -> 执行注销
    cb_cf = _make_callback(f"adm:mo:cf:{target_fid}:0")
    await cb_admin_mcp_oauth_confirm_revoke(cb_cf, fsm)  # type: ignore[arg-type]
    confirm_kb = cb_cf.message.edit_text.await_args.kwargs["reply_markup"]
    confirm_cbs = [b.callback_data for row in confirm_kb.inline_keyboard for b in row]
    assert f"adm:mo:rf:{target_fid}:0" in confirm_cbs

    cb_rf = _make_callback(f"adm:mo:rf:{target_fid}:0")
    await cb_admin_mcp_oauth_revoke_family(cb_rf, fsm, sf, oauth_session_repo=repo)  # type: ignore[arg-type]
    repo.revoke_session_family.assert_awaited_once()
    assert repo.revoke_session_family.await_args.kwargs["family_id"] == target_fid
    cb_rf.answer.assert_awaited_once()
    assert "吊销 2 个令牌" in cb_rf.answer.await_args.args[0]

    # 3. 一键全部下线二次确认 -> 执行全部吊销
    cb_ca = _make_callback("adm:mo:ca")
    await cb_admin_mcp_oauth_confirm_revoke_all(cb_ca, fsm)  # type: ignore[arg-type]
    all_kb = cb_ca.message.edit_text.await_args.kwargs["reply_markup"]
    assert any(b.callback_data == "adm:mo:ra" for row in all_kb.inline_keyboard for b in row)

    repo.list_active_sessions.return_value = []
    cb_ra = _make_callback("adm:mo:ra")
    await cb_admin_mcp_oauth_revoke_all(cb_ra, fsm, sf, oauth_session_repo=repo)  # type: ignore[arg-type]
    repo.revoke_all_active_sessions.assert_awaited_once()
    assert "共吊销 4 个令牌" in cb_ra.answer.await_args.args[0]

    # 4. 数据库表未迁移时优雅降级提示
    repo.list_active_sessions.side_effect = RuntimeError("relation mcp_oauth_tokens does not exist")
    cb_err = _make_callback("adm:mo")
    await cb_admin_mcp_oauth_list(cb_err, fsm, sf, oauth_session_repo=repo)  # type: ignore[arg-type]
    assert "alembic upgrade head" in cb_err.message.edit_text.await_args.args[0]


@pytest.mark.asyncio
async def test_oauth_session_repository_postgres_sql_compilation():
    dialect = postgresql.dialect()
    compiled_sql: list[str] = []

    class _RecordingSession:
        async def execute(self, stmt: Any, params: Any = None) -> Any:
            compiled_sql.append(str(stmt.compile(dialect=dialect)))
            return SimpleNamespace(all=lambda: [], rowcount=2)

    repo = MCPOAuthSessionRepository()
    sess = _RecordingSession()
    now = datetime.now(UTC)

    assert await repo.list_active_sessions(sess, now, limit=200) == []  # type: ignore[arg-type]
    assert await repo.revoke_session_family(sess, family_id="fam-1", now=now) == 2  # type: ignore[arg-type]
    assert await repo.revoke_all_active_sessions(sess, now, global_lock_key=73570022) == 2  # type: ignore[arg-type]

    assert any("GROUP BY" in sql and "LIMIT" in sql and "mcp_oauth_tokens" in sql for sql in compiled_sql)
    assert any("pg_advisory_xact_lock" in sql for sql in compiled_sql)
    assert any("UPDATE mcp_oauth_tokens" in sql and "family_id" in sql for sql in compiled_sql)
    assert any("UPDATE mcp_oauth_tokens" in sql and "revoked_at IS NULL" in sql for sql in compiled_sql)
