"""Tests for the lookup command stream."""

from __future__ import annotations

import asyncio
import json
import logging

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from .lookups import (
    MAX_BACKOFF,
    LookupRequest,
    Lookups,
    SseParser,
    backoff,
    parse_command,
)
from .seenbook import Settings

ACCOUNT = {"platform": "discord", "id": "42", "username": "alice"}
COMMAND = {"id": "c1", "type": "lookup_account", "at": 1, "account": ACCOUNT}
GUARD = 600_000


def request(
    command_id: str = "c1", account_id: str = "42", platform: str = "discord"
) -> LookupRequest:
    return LookupRequest(command_id, platform, account_id, None)


def make(
    session: aiohttp.ClientSession, found: list[LookupRequest] | None = None
) -> Lookups:
    async def lookup(req: LookupRequest) -> None:
        if found is not None:
            found.append(req)

    return Lookups(
        session=session,
        log=logging.getLogger("test"),
        platform="discord",
        lookup=lookup,
        spacing=0,
    )


def test_parse_command() -> None:
    assert parse_command(json.dumps(COMMAND)) == LookupRequest(
        "c1", "discord", "42", "alice"
    )
    no_name = {
        **COMMAND,
        "account": {"platform": "discord", "id": "42", "username": None},
    }
    assert parse_command(json.dumps(no_name)) == LookupRequest(
        "c1", "discord", "42", None
    )
    assert parse_command(json.dumps({**COMMAND, "type": "other"})) is None
    assert (
        parse_command(json.dumps({**COMMAND, "account": {"platform": "discord"}}))
        is None
    )
    assert parse_command("not json") is None
    assert parse_command("[]") is None


def test_sse_parser() -> None:
    parser = SseParser()
    lines = [
        ": comment",
        "event: command",
        "data: {",
        "data: }",
        "",
        "event: ping",
        "data:",
        "",
        "",
    ]
    messages = [m for line in lines if (m := parser.feed(line)) is not None]
    assert messages == [("command", "{\n}"), ("ping", "")]


def test_backoff_doubles_to_five_minutes() -> None:
    assert [backoff(n) for n in range(4)] == [5, 10, 20, 40]
    assert backoff(20) == MAX_BACKOFF


@pytest.mark.asyncio
async def test_accept_dedupes_guards_and_filters_platform() -> None:
    async with aiohttp.ClientSession() as session:
        lookups = make(session)
        assert lookups.accept(request(), 0)
        assert not lookups.accept(request(), GUARD + 1)
        assert not lookups.accept(request("c2"), GUARD - 1)
        assert lookups.accept(request("c3"), GUARD)
        assert not lookups.accept(request("c4", platform="telegram"), 0)
        assert lookups.pending.qsize() == 2  # noqa: PLR2004 - c1 and c3


@pytest.mark.asyncio
async def test_configure_only_runs_when_enabled_and_ready() -> None:
    async with aiohttp.ClientSession() as session:
        lookups = make(session)
        lookups.configure(Settings(), enabled=True)
        assert not lookups.running
        lookups.configure(Settings("http://127.0.0.1:9", "t"), enabled=False)
        assert not lookups.running
        assert lookups.status == "Off."
        lookups.configure(Settings("http://127.0.0.1:9", "t"), enabled=True)
        tasks = list(lookups.tasks)
        lookups.configure(Settings("http://127.0.0.1:9", "t"), enabled=True)
        assert lookups.tasks == tasks
        lookups.stop()
        assert not lookups.running


@pytest.mark.asyncio
async def test_stream_delivers_commands_to_the_lookup() -> None:
    seen_auth: list[str] = []

    async def stream(req: web.Request) -> web.StreamResponse:
        seen_auth.append(req.headers.get("Authorization", ""))
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(req)
        await response.write(b"event: ping\ndata: \n\n")
        for command_id in ("c1", "c1", "c2"):
            body = json.dumps(
                {
                    **COMMAND,
                    "id": command_id,
                    "account": {**ACCOUNT, "id": command_id},
                }
            )
            await response.write(
                f"event: command\nid: {command_id}\ndata: {body}\n\n".encode()
            )
        await asyncio.sleep(5)
        return response

    app = web.Application()
    app.router.add_get("/api/v1/commands/stream", stream)
    found: list[LookupRequest] = []
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        lookups = make(session, found)
        lookups.configure(Settings(str(server.make_url("/")), "sb_x"), enabled=True)
        for _ in range(100):
            if len(found) == 2:  # noqa: PLR2004 - two distinct commands were sent
                break
            await asyncio.sleep(0.02)
        assert lookups.connected
        lookups.stop()
    assert seen_auth == ["Bearer sb_x"]
    assert [r.account_id for r in found] == ["c1", "c2"]


@pytest.mark.asyncio
async def test_refused_stream_backs_off() -> None:
    async def refuse(_req: web.Request) -> web.Response:
        return web.json_response({"error": "bad token"}, status=401)

    app = web.Application()
    app.router.add_get("/api/v1/commands/stream", refuse)
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        lookups = make(session)
        lookups.configure(Settings(str(server.make_url("/")), "sb_x"), enabled=True)
        for _ in range(100):
            if lookups.failures:
                break
            await asyncio.sleep(0.02)
        assert lookups.failures == 1
        assert "HTTP 401" in lookups.status
        assert not lookups.connected
        lookups.stop()
