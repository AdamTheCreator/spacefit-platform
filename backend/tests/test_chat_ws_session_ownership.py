"""Exercise the general chat socket's session boundary with a local database."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import WebSocketDisconnect
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api import chat
from app.core import database
from app.db.base import Base
from app.db.models.chat import ChatMessage, ChatSession
from app.db.models.credential import UserPreferences
from app.services import memory_service, orchestrator


async def test_general_chat_socket_authorizes_each_turn(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(
                lambda sync_conn: Base.metadata.create_all(
                    sync_conn,
                    tables=[
                        ChatSession.__table__,
                        ChatMessage.__table__,
                        UserPreferences.__table__,
                    ],
                )
            )
        async with maker() as db:
            db.add_all(
                [
                    ChatSession(id="owned", user_id="current-user"),
                    ChatSession(id="other", user_id="other-user"),
                ]
            )
            await db.commit()

        monkeypatch.setattr(database, "async_session_factory", maker)
        monkeypatch.setattr(
            chat,
            "get_user_from_token",
            AsyncMock(return_value=SimpleNamespace(id="current-user", tier="free")),
        )
        monkeypatch.setattr(chat, "resolve_user_llm", AsyncMock(return_value=None))
        monkeypatch.setattr(
            memory_service,
            "get_memory_service",
            lambda db: SimpleNamespace(get_context_block=AsyncMock(return_value=None)),
        )
        monkeypatch.setattr(
            chat, "_pre_orchestrator_guardrails", lambda *_: (True, None)
        )
        monkeypatch.setattr(chat.settings, "enable_specialist_routing", True)
        turn = AsyncMock()
        monkeypatch.setattr(chat, "_run_specialist_routing_turn", turn)
        monkeypatch.setattr(chat, "_notify_tenant_candidates", AsyncMock())
        monkeypatch.setattr(
            orchestrator, "generate_conversation_title", AsyncMock(return_value="New")
        )
        history = AsyncMock(wraps=chat.load_session_history)
        monkeypatch.setattr(chat, "load_session_history", history)

        async def messages():
            for session_id in ("other", "missing", "owned"):
                yield json.dumps({"session_id": session_id, "content": "123 Main St"})
            # REST deletion can happen while this socket still has cached history.
            async with maker() as db:
                assert (await db.scalars(select(ChatMessage.session_id))).all() == [
                    "owned"
                ]
                await db.delete(await db.get_one(ChatSession, "owned"))
                await db.commit()
            yield json.dumps({"session_id": "owned", "content": "123 Main St"})
            yield json.dumps({"session_id": None, "content": "123 Main St"})
            raise WebSocketDisconnect()

        socket = SimpleNamespace(
            accept=AsyncMock(), receive_text=messages().__anext__, send_json=AsyncMock()
        )
        await chat.websocket_chat_endpoint(socket, token="test-token")

        events = [call.args[0] for call in socket.send_json.await_args_list]
        assert [event["type"] for event in events] == [
            "error", "error", "message", "error", "session_created", "message"
        ]
        for i in (0, 1, 3):
            assert events[i]["data"] == {"message": "Session not found"}

        new_id = events[4]["data"]["session_id"]
        history.assert_awaited_once_with("owned")
        assert [call.kwargs["session_id"] for call in turn.await_args_list] == [
            "owned", new_id
        ]
        async with maker() as db:
            assert (await db.get_one(ChatSession, new_id)).user_id == "current-user"
            assert (await db.scalars(select(ChatMessage.session_id))).all() == [new_id]
    finally:
        await engine.dispose()
