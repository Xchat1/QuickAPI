"""Coordinate account selection, session refresh and serialized turns on each thread."""

import asyncio
import hashlib
import json
import time
from contextlib import aclosing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from uuid import UUID

import aiohttp

from .errors import UpstreamError
from .session import Outpost, load_file, source_error
from .transport import close_connection, connection_alive, run_turn


def normalize_conversation_id(value: str | None) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    if value.startswith("{"):
        try:
            value = json.loads(value).get("session_id", "")
        except (ValueError, AttributeError, RecursionError):
            return None
    if not isinstance(value, str) or len(value) != 36:
        return None
    try:
        parsed = str(UUID(value))
        return parsed if value.lower() == parsed else None
    except ValueError:
        return None


def _positive(value, default):
    return value if value and value > 0 else default


def _account_config(quick: dict, account: dict) -> dict:
    config = dict(quick)
    if account.get("outpost_url"):
        config.update(
            session_file="",
            outpost_url=account["outpost_url"],
            outpost_token=account["outpost_token"],
        )
    elif account.get("session_file"):
        config.update(session_file=account["session_file"], outpost_url="", outpost_token="")
    config["cooldown_seconds"] = _positive(
        account.get("cooldown_seconds"), _positive(quick.get("cooldown_seconds"), 60)
    )
    return config


class Lane:
    def __init__(self, name: str, config: dict):
        self.name = name
        self.config = config
        self.source = "spawned"
        if config.get("session_file"):
            self.source = "file"
        elif config.get("outpost_url"):
            self.source = "attached"
        self.cached = None
        self.fetched_at = 0.0
        self.outpost = None
        self.lock = asyncio.Lock()
        self.until = 0.0
        self.last_error = ""

    async def session(self, http: aiohttp.ClientSession, *, force: bool = False) -> dict:
        async with self.lock:
            if http is None or http.closed:
                raise source_error("Quick bridge has stopped")
            now = time.monotonic()
            ttl = _positive(self.config.get("session_ttl_seconds"), 600)
            if self.cached is not None and not force and now - self.fetched_at < ttl:
                expires = self.cached.get("usable_until")
                if not expires or expires > time.time() + 1:
                    return self.cached
            if self.source == "file":
                data = await asyncio.to_thread(load_file, self.config["session_file"])
            else:
                if (
                    self.outpost
                    and self.outpost.process
                    and self.outpost.process.returncode is not None
                ):
                    await self.outpost.close()
                    self.outpost = None
                if self.outpost is None:
                    if self.source == "attached":
                        self.outpost = Outpost.attach(
                            self.config["outpost_url"], self.config["outpost_token"]
                        )
                    else:
                        self.outpost = await Outpost.spawn(http, self.config)
                data = await self.outpost.fetch(http)
            self.cached = data
            self.fetched_at = time.monotonic()
            return data

    def note_error(self, error: UpstreamError) -> None:
        # Session errors are authored locally. Never expose raw upstream text from one client to another.
        if error.code == "session_unavailable":
            self.cached = None
            self.last_error = str(error)
        elif error.code == "content_filter" or (
            error.status < 500 and error.status not in (401, 403)
        ):
            return
        else:
            self.last_error = f"Quick upstream returned HTTP {error.status}"
        if error.status in (401, 403, 500, 502, 503):
            self.until = time.monotonic() + self.config["cooldown_seconds"]

    async def probe(self, http: aiohttp.ClientSession) -> None:
        try:
            await self.session(http, force=True)
        except UpstreamError as exc:
            self.note_error(exc)
        else:
            self.last_error = ""
            self.until = 0.0

    async def close(self) -> None:
        async with self.lock:
            if self.outpost:
                await self.outpost.close()
            self.outpost = None
            self.cached = None


def _digest(text: str) -> bytes:
    return hashlib.sha256(text.encode("utf-8")).digest()


@dataclass
class Conversation:
    thread_id: str | None
    lane: Lane | None = None
    pinned: bool = False
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    connection: dict = field(default_factory=dict)
    references: int = 0
    last_used: float = field(default_factory=time.monotonic)
    auth_identity: tuple | None = None
    history: tuple | None = None

    def delta(self, prompt: str, tail: str) -> tuple[str, tuple | None]:
        # Keep two digests and a character count, even for very large histories.
        if not self.thread_id or not tail or not prompt.endswith(tail):
            return prompt, None
        prefix = _digest(prompt[: -len(tail)])
        updated = (prefix, len(tail), _digest(tail))
        if self.history and connection_alive(self.connection):
            previous_prefix, length, previous_tail = self.history
            if (
                previous_prefix == prefix
                and tail[length : length + 1] == "\n"
                and _digest(tail[:length]) == previous_tail
            ):
                extra = tail[length:].lstrip("\n")
                if extra:
                    return extra, updated
        return prompt, updated


class Bridge:
    def __init__(self, config: dict):
        self.quick = config["quick"]
        self.server = config["server"]
        accounts = self.quick.get("accounts") or [{"name": "default"}]
        self.lanes = [
            Lane(
                account.get("name") or f"account-{index + 1}", _account_config(self.quick, account)
            )
            for index, account in enumerate(accounts)
        ]
        self.conversations: dict[str, Conversation] = {}
        self.http: aiohttp.ClientSession | None = None
        self._background = []
        self._next = 0
        self._active = 0

    async def start(self) -> None:
        if self.http is not None:
            return
        # Outpost calls always go directly to the configured instance. The transport
        # resolves its proxy independently for cloud requests.
        # Idle pooled WebSockets retain connector slots. Per-turn concurrency and
        # the conversation cache already bound connections; the aiohttp default of
        # 100 would stall both new turns and local session refreshes behind idle WS.
        self.http = aiohttp.ClientSession(
            trust_env=False,
            cookie_jar=aiohttp.DummyCookieJar(),
            connector=aiohttp.TCPConnector(limit=0),
        )
        try:
            await self.refresh_sessions()
            self._background.append(asyncio.create_task(self._housekeeping()))
            interval = self.quick.get("health_probe_seconds", 300)
            if interval > 0:
                self._background.append(asyncio.create_task(self._probe_loop(interval)))
        except BaseException:
            await self.close()
            raise

    async def refresh_sessions(self) -> None:
        """Recheck the configured login sources without starting a chat turn."""
        if self.http is not None:
            await asyncio.gather(*(lane.probe(self.http) for lane in self.lanes))

    async def _probe_loop(self, interval: int) -> None:
        while True:
            await asyncio.sleep(interval)
            await self.refresh_sessions()

    async def _sweep(self) -> None:
        now = time.monotonic()
        ttl = _positive(self.quick.get("conn_idle_ttl_seconds"), 3600)
        capacity = _positive(self.quick.get("max_pooled_conns"), 256)
        idle = sorted(
            (entry for entry in self.conversations.values() if not entry.references),
            key=lambda entry: entry.last_used,
        )
        removed = []
        for entry in idle:
            if now - entry.last_used < ttl and len(self.conversations) <= capacity:
                break
            self.conversations.pop(entry.thread_id)
            removed.append(entry)
        if removed:
            await asyncio.gather(*(close_connection(entry.connection) for entry in removed))

    async def discard_conversation(self, key: str) -> None:
        """Release an idle one-shot conversation created by the server tool loop."""
        entry = self.conversations.get(key)
        if entry is not None and not entry.references:
            del self.conversations[key]
            await close_connection(entry.connection)

    async def _housekeeping(self) -> None:
        while True:
            await asyncio.sleep(min(60, _positive(self.quick.get("conn_idle_ttl_seconds"), 3600)))
            await self._sweep()

    async def close(self) -> None:
        http, self.http = self.http, None
        for task in self._background:
            task.cancel()
        await asyncio.gather(*self._background, return_exceptions=True)
        self._background.clear()
        entries = list(self.conversations.values())
        self.conversations.clear()
        try:
            await asyncio.gather(*(close_connection(entry.connection) for entry in entries))
        finally:
            if http:
                await http.close()
            await asyncio.gather(*(lane.close() for lane in self.lanes))

    def health(self) -> dict:
        now = time.monotonic()
        info = []
        available = self.http is not None
        for lane in self.lanes:
            cooled = lane.until > now
            ready = self.http is not None and lane.cached is not None and not lane.last_error
            available = available and ready
            entry = {
                "name": lane.name,
                "state": "cooled" if cooled else ("live" if ready else "degraded"),
                "session_source": lane.source,
                "pooled_conversations": sum(
                    item.lane is lane for item in self.conversations.values()
                ),
            }
            if lane.last_error:
                entry["last_error"] = lane.last_error
            if cooled:
                entry["until"] = datetime.fromtimestamp(
                    time.time() + lane.until - now, timezone.utc
                ).isoformat()
            info.append(entry)
        return {
            "upstream_state": "ok" if available else "degraded",
            "lanes": len(info),
            "lanes_detail": info,
        }

    def _pick(self, exclude: Lane | None = None) -> Lane | None:
        for _ in self.lanes:
            lane = self.lanes[self._next]
            self._next = (self._next + 1) % len(self.lanes)
            if lane is not exclude and lane.until <= time.monotonic():
                return lane
        return None

    async def turn(
        self,
        *,
        prompt: str,
        agent_mode: str,
        thinking_effort: str = "",
        attachments: list | None = None,
        conversation_id: str | None = None,
        tail: str = "",
        final: str = "",
    ):
        if self.http is None:
            raise source_error("Quick bridge has not started")
        if self._active >= (self.server.get("max_concurrency") or 16):
            raise UpstreamError("Too many concurrent Quick turns", status=429, code="rate_limited")
        deadline = time.monotonic() + _positive(self.server.get("turn_timeout_seconds"), 600)
        key = normalize_conversation_id(conversation_id)
        self._active += 1
        try:
            await self._sweep()
            if key:
                entry = self.conversations.get(key)
                if entry is None:
                    entry = self.conversations[key] = Conversation(key)
            else:
                entry = Conversation(None)
            entry.references += 1
            try:
                events = self._serve(
                    entry, prompt, agent_mode, thinking_effort, attachments or [], tail, final
                )
                async with aclosing(events):
                    while True:
                        try:
                            event = await asyncio.wait_for(
                                anext(events), deadline - time.monotonic()
                            )
                        except StopAsyncIteration:
                            break
                        except asyncio.TimeoutError:
                            raise UpstreamError(
                                "Quick turn timed out", status=504, code="timeout"
                            ) from None
                        yield event
            finally:
                entry.last_used = time.monotonic()
                entry.references -= 1
                if key:
                    await self._sweep()
        finally:
            self._active -= 1

    async def _serve(
        self,
        entry: Conversation,
        prompt: str,
        agent_mode: str,
        effort: str,
        attachments: list,
        tail: str,
        final: str,
    ):
        async with entry.lock:
            lane = entry.lane if entry.pinned else self._pick()
            if lane is None or lane.until > time.monotonic():
                detail = (
                    lane.last_error
                    if lane
                    else next((s.last_error for s in self.lanes if s.last_error), "")
                )
                raise source_error(
                    "No Quick account is available" + (f". {detail}" if detail else "")
                )
            switched = refreshed = False
            while True:
                pinned_before_attempt = entry.pinned
                entry.lane = lane
                session = None
                emitted = False
                try:
                    session = await lane.session(self.http)
                    if entry.thread_id:
                        identity = (
                            session.get("actor_arn"),
                            session.get("ws_host"),
                            session.get("outpost_id"),
                            _digest(session["id_token"]),
                        )
                        if entry.auth_identity != identity:
                            await close_connection(entry.connection)
                            entry.history = None
                            entry.auth_identity = identity
                    outgoing, watermark = entry.delta(prompt, tail)
                    turns = run_turn(
                        self.http,
                        session,
                        prompt=outgoing,
                        agent_mode=agent_mode,
                        thinking_effort=effort or self.quick.get("thinking_effort", ""),
                        attachments=attachments,
                        thread_id=entry.thread_id,
                        create_thread=not entry.pinned,
                        connection=entry.connection if entry.thread_id else None,
                        proxy=self.quick.get("proxy"),
                        locale=self.quick.get("user_locale", "zh-CN"),
                        timezone=self.quick.get("user_timezone", "Asia/Shanghai"),
                        surface_type=self.quick.get("surface_type", "QUICK_WORK_DESKTOP_WINDOWS"),
                        channel=self.quick.get("channel", "prod"),
                        origin=self.quick.get("origin", "https://quick.aws.com"),
                        handshake_timeout=_positive(
                            self.quick.get("handshake_timeout_seconds"), 10
                        ),
                        strict_handshake=self.quick.get("strict_handshake", False),
                        final=final,
                    )
                    # Once a send can have occurred, abandoning the request must not
                    # allow a following request on this thread to move to another account.
                    entry.pinned = True
                    async with aclosing(turns):
                        async for event in turns:
                            emitted = True
                            if event[0] == "done":
                                entry.history = watermark
                                lane.until = 0.0
                                lane.last_error = ""
                            yield event
                    return
                except UpstreamError as exc:
                    before_send = not emitted and (
                        session is None or getattr(exc, "before_turn", False)
                    )
                    if before_send:
                        entry.pinned = pinned_before_attempt
                    if session is not None and exc.status == 401:
                        if lane.cached is session:
                            lane.cached = None
                        if before_send and not refreshed:
                            refreshed = True
                            continue
                    lane.note_error(exc)
                    if (
                        before_send
                        and not entry.pinned
                        and not switched
                        and lane.until > time.monotonic()
                    ):
                        alternate = self._pick(exclude=lane)
                        if alternate is not None:
                            lane, switched = alternate, True
                            continue
                    raise
