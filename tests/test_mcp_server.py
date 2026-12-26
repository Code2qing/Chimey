"""端到端测试无状态 Streamable HTTP MCP Server、Bearer Token 鉴权、生命周期与全部 5 个只读工具。"""

import signal
import socket
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
import uvicorn
from starlette.testclient import TestClient

from src.mcp import (
    BearerTokenAuthMiddleware,
    MCPConfigError,
    MCPServerConfig,
    MCPServerRunner,
    MCPToolContext,
    create_mcp_http_app,
    validate_mcp_auth_token,
)
from src.mcp.__main__ import _prepare_standalone_runtime
from src.mcp.server import ManagedUvicornServer

MCP_HEADERS = {
    "Authorization": "Bearer test-secret-token",
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
    "Host": "mcp.example.com",
}


class _FakeSessionFactory:
    def __init__(self, session: AsyncMock) -> None:
        self._session = session
        self.open_count = 0

    @asynccontextmanager
    async def __call__(self):
        self.open_count += 1
        yield self._session


def _build_test_context(
    *,
    allowed_chat_ids: frozenset[int] | None = None,
) -> tuple[MCPToolContext, _FakeSessionFactory, AsyncMock, AsyncMock, AsyncMock, AsyncMock]:
    fake_session = AsyncMock()
    session_factory = _FakeSessionFactory(fake_session)
    chat_repo = AsyncMock()
    message_repo = AsyncMock()
    user_repo = AsyncMock()
    search_service = AsyncMock()

    chat_active = SimpleNamespace(
        chat_id=-1001,
        title="Dev Group",
        timezone="Asia/Shanghai",
        is_active=True,
    )
    chat_archive = SimpleNamespace(
        chat_id=-1002,
        title="Archive Group",
        timezone="America/New_York",
        is_active=False,
    )
    meta_by_id = {
        -1001: (-1001, "Dev Group", "Asia/Shanghai"),
        -1002: (-1002, "Archive Group", "America/New_York"),
    }

    async def fake_get_metadata(_session: Any, chat_id: int):
        return meta_by_id.get(chat_id)

    chat_repo.get_chat_metadata.side_effect = fake_get_metadata
    chat_repo.list_chats_with_activity.return_value = [
        {
            "chat": chat_active,
            "latest_message_at": datetime(2026, 12, 20, 12, 0, tzinfo=UTC),
            "estimated_message_count": 12000,
            "estimated_chunk_count": 300,
        },
        {
            "chat": chat_archive,
            "latest_message_at": None,
            "estimated_message_count": 0,
            "estimated_chunk_count": 0,
        },
    ]

    user_repo.resolve_user_by_name.return_value = []
    message_repo.search_chat_history.return_value = (
        [
            {
                "message_id": 101,
                "speaker": "Alice",
                "text": "hello world",
                "time": "2026-12-20 20:00:00",
                "reply_to_message_id": None,
            }
        ],
        False,
    )
    message_repo.get_message_context.return_value = {
        "target_message_id": 101,
        "target_message": {"message_id": 101, "speaker": "Alice", "text": "hello world", "is_target": True},
        "messages": [{"message_id": 101, "speaker": "Alice", "text": "hello world", "is_target": True}],
        "before_count": 0,
        "after_count": 0,
    }
    message_repo.count_messages_or_events.return_value = {
        "matching_count": 3,
        "keywords": ["午饭"],
        "samples": [{"message_id": 101, "speaker": "Alice", "text": "去吃午饭", "time": "2026-12-20 12:00:00"}],
        "note": "check context",
    }
    search_service.compute_query_embedding.return_value = ([0.1, 0.2], 0.01)
    search_service.retrieve_stage1.return_value = [
        {
            "id": 9,
            "raw_content": "[message_id: 101] Alice: 讨论 MCP 架构",
            "start_time": datetime(2026, 12, 20, 10, 0, tzinfo=UTC),
            "end_time": datetime(2026, 12, 20, 10, 30, tzinfo=UTC),
        }
    ]
    search_service.finalize_rerank.side_effect = lambda **kwargs: kwargs["candidates"][: kwargs["final_limit"]]

    ctx = MCPToolContext(
        session_factory=session_factory,
        allowed_chat_ids=allowed_chat_ids,
        chat_repo=chat_repo,
        message_repo=message_repo,
        user_repo=user_repo,
        search_service=search_service,
    )
    return ctx, session_factory, chat_repo, message_repo, user_repo, search_service


def _rpc(
    client: TestClient,
    method: str,
    params: dict[str, Any] | None = None,
    req_id: int = 1,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
    if params is not None:
        payload["params"] = params
    resp = client.post("/mcp", json=payload, headers=headers or MCP_HEADERS)
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_validate_auth_token_and_config_paths():
    with pytest.raises(MCPConfigError):
        validate_mcp_auth_token(None)
    with pytest.raises(MCPConfigError):
        validate_mcp_auth_token("   ")
    assert validate_mcp_auth_token("  tok123 ") == "tok123"

    cfg = MCPServerConfig(path="custom/mcp/", health_path="status/", auth_token="tok")
    assert cfg.path == "/custom/mcp"
    assert cfg.health_path == "/status"

    with pytest.raises(MCPConfigError):
        MCPServerConfig(path="/healthz", health_path="/healthz", auth_token="tok")


def test_create_mcp_http_app_requires_non_empty_token():
    ctx, *_ = _build_test_context()
    with pytest.raises(MCPConfigError):
        create_mcp_http_app(MCPServerConfig(auth_token=None), ctx)


@pytest.mark.asyncio
async def test_auth_middleware_handles_non_ascii_and_head_without_500():
    async def dummy_app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    middleware = BearerTokenAuthMiddleware(dummy_app, auth_token="secret-中文-token")

    # 1. 非法 UTF-8 / 非 ASCII Authorization 头 -> 401（绝不抛 TypeError/500）
    sent_bad: list[dict[str, Any]] = []

    async def send_bad(msg: dict[str, Any]) -> None:
        sent_bad.append(msg)

    await middleware(
        {
            "type": "http",
            "method": "POST",
            "path": "/mcp",
            "headers": [(b"authorization", b"Bearer \xff\xfe")],
        },
        AsyncMock(),
        send_bad,
    )
    assert sent_bad[0]["status"] == 401

    # 2. 合法非 ASCII UTF-8 Token 匹配 -> 200
    sent_ok: list[dict[str, Any]] = []

    async def send_ok(msg: dict[str, Any]) -> None:
        sent_ok.append(msg)

    await middleware(
        {
            "type": "http",
            "method": "POST",
            "path": "/mcp",
            "headers": [(b"authorization", "Bearer secret-中文-token".encode())],
        },
        AsyncMock(),
        send_ok,
    )
    assert sent_ok[0]["status"] == 200

    # 3. 未鉴权 HEAD /mcp -> 401 且 body 必须为空（防止 h11 LocalProtocolError）
    sent_head: list[dict[str, Any]] = []

    async def send_head(msg: dict[str, Any]) -> None:
        sent_head.append(msg)

    await middleware(
        {"type": "http", "method": "HEAD", "path": "/mcp", "headers": []},
        AsyncMock(),
        send_head,
    )
    assert sent_head[0]["status"] == 401
    assert sent_head[1]["body"] == b""

    # 4. WebSocket scope 直接拒绝关闭
    sent_ws: list[dict[str, Any]] = []

    async def send_ws(msg: dict[str, Any]) -> None:
        sent_ws.append(msg)

    await middleware({"type": "websocket", "path": "/mcp", "headers": []}, AsyncMock(), send_ws)
    assert sent_ws == [{"type": "websocket.close", "code": 1008}]


def test_auth_middleware_and_healthz_and_reverse_proxy_host():
    ctx, *_ = _build_test_context()
    app = create_mcp_http_app(MCPServerConfig(auth_token="test-secret-token"), ctx)

    with TestClient(app) as client:
        # 健康检查免鉴权
        health = client.get("/healthz", headers={"Host": "mcp.example.com"})
        assert health.status_code == 200
        assert health.json() == {"status": "ok"}

        # 缺失或错误 Token 返回 401
        no_auth = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert no_auth.status_code == 401
        assert no_auth.headers.get("www-authenticate") == "Bearer"

        bad_auth = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            headers={"Authorization": "Bearer wrong-token", "Accept": "application/json, text/event-stream"},
        )
        assert bad_auth.status_code == 401

        # 未鉴权 HEAD /mcp 正常返回 401 且无协议错误
        head_resp = client.head("/mcp")
        assert head_resp.status_code == 401
        assert head_resp.content == b""

        # 带自定义反代 Host 头与正确 Token 可无状态连续请求（不会触发 421）
        res1 = _rpc(client, "tools/list", req_id=1)
        res2 = _rpc(client, "tools/list", req_id=2)
        assert res1["result"]["tools"] == res2["result"]["tools"]


def test_mcp_exposes_strictly_five_readonly_tools_without_web_search():
    ctx, *_ = _build_test_context()
    app = create_mcp_http_app(MCPServerConfig(auth_token="test-secret-token"), ctx)

    with TestClient(app) as client:
        data = _rpc(client, "tools/list")
        tools = data["result"]["tools"]
        names = {t["name"] for t in tools}
        assert names == {
            "list_chats",
            "search_chat_history",
            "get_message_context",
            "count_messages_or_events",
            "search_episodic_memory",
            "get_user_memory",
            "get_group_memory",
        }
        assert "web_search" not in names

        for tool in tools:
            assert tool["annotations"]["readOnlyHint"] is True
            if tool["name"] != "list_chats":
                assert "chat_id" in tool["inputSchema"]["required"]


def test_mcp_all_five_tools_happy_path_and_single_session_and_chat_scoped_user():
    ctx, session_factory, chat_repo, message_repo, user_repo, _search_service = _build_test_context()
    app = create_mcp_http_app(MCPServerConfig(auth_token="test-secret-token"), ctx)

    with TestClient(app) as client:
        # 1. list_chats
        r_list = _rpc(
            client,
            "tools/call",
            {"name": "list_chats", "arguments": {"keyword": "Dev", "active_only": True}},
            req_id=1,
        )
        assert not r_list["result"].get("isError")
        structured = r_list["result"]["structuredContent"]
        assert structured["total"] == 2
        assert structured["chats"][0]["chat_id"] == -1001
        assert structured["chats"][0]["latest_message_time"] == "2026-12-20 20:00:00"
        assert structured["chats"][0]["estimated_message_count"] == 12000
        assert "+08:00" in structured["chats"][0]["current_time"]

        # 2. search_chat_history（单会话复用 + 传 chat_id 限定用户解析范围）
        opens_before = session_factory.open_count
        r_hist = _rpc(
            client,
            "tools/call",
            {
                "name": "search_chat_history",
                "arguments": {
                    "chat_id": -1001,
                    "start_time": "2026-12-20T00:00:00+08:00",
                    "end_time": "2026-12-20T23:59:59+08:00",
                    "speaker_name": "Alice",
                    "keywords": "hello",
                },
            },
            req_id=2,
        )
        assert not r_hist["result"].get("isError")
        assert session_factory.open_count == opens_before + 1
        chat_repo.get_chat.assert_not_called()
        assert user_repo.resolve_user_by_name.call_args.kwargs["chat_id"] == -1001

        # 3. get_message_context（单会话复用）
        opens_before = session_factory.open_count
        r_ctx = _rpc(
            client,
            "tools/call",
            {"name": "get_message_context", "arguments": {"chat_id": -1001, "message_id": 101, "limit": 8}},
            req_id=3,
        )
        assert not r_ctx["result"].get("isError")
        assert session_factory.open_count == opens_before + 1
        assert message_repo.get_message_context.call_args.kwargs["before_limit"] == 8

        # 4. count_messages_or_events（单会话复用 + 用户解析带 chat_id）
        opens_before = session_factory.open_count
        r_cnt = _rpc(
            client,
            "tools/call",
            {
                "name": "count_messages_or_events",
                "arguments": {
                    "chat_id": -1001,
                    "start_time": "2026-12-20T00:00:00+08:00",
                    "end_time": "2026-12-20T23:59:59+08:00",
                    "keywords": ["午饭"],
                    "speaker_name": "Alice",
                },
            },
            req_id=4,
        )
        assert not r_cnt["result"].get("isError")
        assert session_factory.open_count == opens_before + 1
        assert user_repo.resolve_user_by_name.call_args.kwargs["chat_id"] == -1001

        # 5. search_episodic_memory
        r_mem = _rpc(
            client,
            "tools/call",
            {"name": "search_episodic_memory", "arguments": {"chat_id": -1001, "query": "MCP 架构"}},
            req_id=5,
        )
        assert not r_mem["result"].get("isError")
        mem_data = r_mem["result"]["structuredContent"]
        assert mem_data["total"] == 1
        assert mem_data["chunks"][0]["chunk_id"] == 9


def test_mcp_allowlist_and_validation_error_guards():
    ctx, _sf, _chat_repo, message_repo, _user_repo, search_service = _build_test_context(
        allowed_chat_ids=frozenset({-1001})
    )
    app = create_mcp_http_app(
        MCPServerConfig(auth_token="test-secret-token", allowed_chat_ids=frozenset({-1001})),
        ctx,
    )

    with TestClient(app) as client:
        # 越权访问未在白名单内的群组 -> isError=True 且不会查消息表
        denied = _rpc(
            client,
            "tools/call",
            {
                "name": "search_chat_history",
                "arguments": {
                    "chat_id": -1002,
                    "start_time": "2026-12-20T00:00:00+08:00",
                    "end_time": "2026-12-20T23:59:59+08:00",
                },
            },
            req_id=1,
        )
        assert denied["result"]["isError"] is True
        assert "Access denied" in denied["result"]["content"][0]["text"]
        message_repo.search_chat_history.assert_not_called()

        # keywords 为空列表或全空白 -> 拒绝
        empty_kw = _rpc(
            client,
            "tools/call",
            {
                "name": "count_messages_or_events",
                "arguments": {
                    "chat_id": -1001,
                    "start_time": "2026-12-20T00:00:00+08:00",
                    "end_time": "2026-12-20T23:59:59+08:00",
                    "keywords": [],
                },
            },
            req_id=2,
        )
        assert empty_kw["result"]["isError"] is True

        blank_kw = _rpc(
            client,
            "tools/call",
            {
                "name": "count_messages_or_events",
                "arguments": {
                    "chat_id": -1001,
                    "start_time": "2026-12-20T00:00:00+08:00",
                    "end_time": "2026-12-20T23:59:59+08:00",
                    "keywords": ["   "],
                },
            },
            req_id=3,
        )
        assert blank_kw["result"]["isError"] is True

        # search_episodic_memory 非法时间 -> 明确提示时间格式错误且不调 Embedding
        bad_time = _rpc(
            client,
            "tools/call",
            {
                "name": "search_episodic_memory",
                "arguments": {"chat_id": -1001, "query": "test", "start_time": "not-a-date"},
            },
            req_id=4,
        )
        assert bad_time["result"]["isError"] is True
        assert "Invalid timestamp format" in bad_time["result"]["content"][0]["text"]
        search_service.compute_query_embedding.assert_not_called()

        # search_episodic_memory 内部非时间 ValueError 不会被误报为时间格式错误
        search_service.compute_query_embedding.side_effect = ValueError("vector dim mismatch")
        internal_err = _rpc(
            client,
            "tools/call",
            {"name": "search_episodic_memory", "arguments": {"chat_id": -1001, "query": "test"}},
            req_id=5,
        )
        assert internal_err["result"]["isError"] is True
        assert "Invalid timestamp format" not in internal_err["result"]["content"][0]["text"]

        # 超 int64 范围的 chat_id / 非正游标被参数校验拦截
        overflow = _rpc(
            client,
            "tools/call",
            {"name": "get_message_context", "arguments": {"chat_id": 2**80, "message_id": 1}},
            req_id=6,
        )
        assert overflow["result"]["isError"] is True


def test_managed_uvicorn_does_not_override_process_signals():
    before_sigint = signal.getsignal(signal.SIGINT)
    before_sigterm = signal.getsignal(signal.SIGTERM)
    server = ManagedUvicornServer(uvicorn.Config(app=AsyncMock(), host="127.0.0.1", port=0))
    with server.capture_signals():
        assert signal.getsignal(signal.SIGINT) is before_sigint
        assert signal.getsignal(signal.SIGTERM) is before_sigterm


@pytest.mark.asyncio
async def test_mcp_server_runner_detects_port_conflict_and_graceful_stop():
    ctx, *_ = _build_test_context()
    # 先占用一个临时本机端口，验证 start_and_wait_ready 快速抛错而非静默挂死
    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    blocker.bind(("127.0.0.1", 0))
    blocker.listen(1)
    occupied_port = blocker.getsockname()[1]
    try:
        runner_fail = MCPServerRunner(
            MCPServerConfig(host="127.0.0.1", port=occupied_port, auth_token="test-secret-token"),
            ctx,
        )
        with pytest.raises(RuntimeError, match="MCP Server 启动失败"):
            await runner_fail.start_and_wait_ready(timeout=5.0)
    finally:
        blocker.close()

    # 再找一个空闲端口，验证正常启动就绪与柔和退出
    probe_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe_sock.bind(("127.0.0.1", 0))
    free_port = probe_sock.getsockname()[1]
    probe_sock.close()

    runner_ok = MCPServerRunner(
        MCPServerConfig(host="127.0.0.1", port=free_port, auth_token="test-secret-token"),
        ctx,
    )
    task = await runner_ok.start_and_wait_ready(timeout=5.0)
    assert not task.done()
    runner_ok.stop()
    await task


@pytest.mark.asyncio
async def test_standalone_runtime_still_probes_dimensions_when_init_db_fails(monkeypatch):
    monkeypatch.setattr("src.mcp.__main__.check_encryption_key", lambda: None)
    monkeypatch.setattr("src.mcp.__main__.init_db", AsyncMock(side_effect=PermissionError("read-only role")))
    probe_mock = AsyncMock(return_value=1024)
    monkeypatch.setattr("src.mcp.__main__.probe_db_embedding_dimensions", probe_mock)
    load_mock = AsyncMock()
    monkeypatch.setattr("src.mcp.__main__.global_config_store.load", load_mock)

    await _prepare_standalone_runtime()
    probe_mock.assert_awaited_once()
    load_mock.assert_awaited_once()
