"""Twitch Helix calls the chat recorder needs: look up a channel's user ID, subscribe
an EventSub WebSocket session to channel.chat.message, ask whether a channel is live,
and keep the user access token alive while a recording runs.

Needs a Twitch developer app's client ID and a user access token for the account the
recorder reads chat as (scope user:read:chat). They come from the environment
(TWITCH_CLIENT_ID, TWITCH_USER_TOKEN) and are never logged.

Tokens expire. With TWITCH_REFRESH_TOKEN (and TWITCH_CLIENT_SECRET for a Confidential
app) the recorder gets a new access token when Helix answers 401, and checks the token
at /oauth2/validate when it starts and every hour after, as Twitch asks of apps that
hold an OAuth session. Twitch may hand back a new refresh token with each refresh; set
TWITCH_TOKEN_FILE to a private file outside the corpus and the repo to keep the newest
pair across restarts. Without it the new pair lives only in memory.

Written against Twitch's documented API but not yet run against Twitch itself: that
needs the developer app and token from the plan's "What needs you" list. The tests
run it against a local stand-in for Helix and the token endpoint.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import Awaitable, Callable
from pathlib import Path

import aiohttp

log = logging.getLogger(__name__)

HELIX = "https://api.twitch.tv/helix"
ID_BASE = "https://id.twitch.tv/oauth2"
EVENTSUB_WS = "wss://eventsub.wss.twitch.tv/ws"
VALIDATE_EVERY_S = 3600.0


class TwitchError(RuntimeError):
    pass


class Tokens:
    """A user access token, refreshed when it stops working. One instance is shared by
    every subscription in a process: Twitch allows at most 50 live access tokens per
    refresh token, so refreshes happen in one place, one at a time."""

    def __init__(self, client_id: str, access_token: str, refresh_token: str | None = None,
                 client_secret: str | None = None, token_file: Path | None = None, id_base: str = ID_BASE):
        self.client_id = client_id
        self.access_token = access_token
        self.refresh_token = refresh_token
        self.client_secret = client_secret
        self.token_file = Path(token_file) if token_file else None
        self.id_base = id_base
        self.refreshes = 0
        self._lock: asyncio.Lock | None = None

    def __repr__(self) -> str:  # never show the tokens
        return f"Tokens(client_id={self.client_id!r}, can_refresh={self.can_refresh})"

    @property
    def can_refresh(self) -> bool:
        return bool(self.refresh_token)

    def headers(self) -> dict:
        return {"Client-Id": self.client_id, "Authorization": f"Bearer {self.access_token}"}

    async def refresh(self, session: aiohttp.ClientSession, stale: str | None = None) -> None:
        """Swap in a new access token. stale is the token that failed: if another call
        has already replaced it, nothing is done."""
        if not self.can_refresh:
            raise TwitchError("the Twitch access token stopped working and there is no TWITCH_REFRESH_TOKEN")
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            if stale is not None and stale != self.access_token:
                return
            form = {"grant_type": "refresh_token", "refresh_token": self.refresh_token, "client_id": self.client_id}
            if self.client_secret:
                form["client_secret"] = self.client_secret
            async with session.post(f"{self.id_base}/token", data=form) as resp:
                status = resp.status
                body = await resp.json(content_type=None)
            if status != 200:
                raise TwitchError(f"token refresh: HTTP {status} {body.get('message', '')}; "
                                  "sign the bot account in again")
            new_refresh = body.get("refresh_token") or self.refresh_token
            changed = new_refresh != self.refresh_token
            self.access_token, self.refresh_token = body["access_token"], new_refresh
            self.refreshes += 1
            self.save()
            log.info("Twitch access token refreshed")
            if changed and self.token_file is None:
                log.warning("Twitch issued a new refresh token; set TWITCH_TOKEN_FILE so it survives a restart")

    async def validate(self, session: aiohttp.ClientSession) -> dict:
        """Check the token at /oauth2/validate, refreshing it once if it has expired."""
        for attempt in (0, 1):
            token = self.access_token
            async with session.get(f"{self.id_base}/validate", headers={"Authorization": f"OAuth {token}"}) as resp:
                status = resp.status
                body = await resp.json(content_type=None)
            if status == 200:
                if "user:read:chat" not in (body.get("scopes") or []):
                    raise TwitchError("the Twitch token lacks the user:read:chat scope")
                return body
            if status != 401 or attempt or not self.can_refresh:
                raise TwitchError(f"token validation: HTTP {status} {body.get('message', '')}".strip())
            await self.refresh(session, stale=token)
        raise AssertionError("unreachable")

    async def request(self, session: aiohttp.ClientSession, method: str, url: str, **kw) -> tuple[int, dict]:
        """A Helix call that refreshes the token and tries again once on 401."""
        for attempt in (0, 1):
            token = self.access_token
            async with session.request(method, url, headers=self.headers(), **kw) as resp:
                status = resp.status
                body = await resp.json(content_type=None) if resp.content_length != 0 else None
            if status != 401 or attempt or not self.can_refresh:
                return status, body or {}
            await self.refresh(session, stale=token)
        raise AssertionError("unreachable")

    def save(self) -> None:
        """Write the newest pair to the token file, readable by its owner only."""
        if self.token_file is None:
            return
        tmp = self.token_file.with_name(self.token_file.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump({"access_token": self.access_token, "refresh_token": self.refresh_token}, fh)
        os.replace(tmp, self.token_file)


def credentials() -> tuple[str, str]:
    client_id, token = os.environ.get("TWITCH_CLIENT_ID"), os.environ.get("TWITCH_USER_TOKEN")
    if not client_id or not token:
        raise TwitchError("set TWITCH_CLIENT_ID and TWITCH_USER_TOKEN to record Twitch chat")
    return client_id, token


def tokens_from_env() -> Tokens:
    """TWITCH_CLIENT_ID and TWITCH_USER_TOKEN, plus the optional TWITCH_REFRESH_TOKEN,
    TWITCH_CLIENT_SECRET and TWITCH_TOKEN_FILE. Once the token file exists, its pair
    wins over the environment's, since it holds the newest one."""
    env = os.environ
    token_file = Path(env["TWITCH_TOKEN_FILE"]) if env.get("TWITCH_TOKEN_FILE") else None
    stored = json.loads(token_file.read_text()) if token_file is not None and token_file.exists() else {}
    client_id = env.get("TWITCH_CLIENT_ID")
    access = stored.get("access_token") or env.get("TWITCH_USER_TOKEN")
    if not client_id or not access:
        raise TwitchError("set TWITCH_CLIENT_ID and TWITCH_USER_TOKEN to record Twitch chat")
    return Tokens(client_id, access, stored.get("refresh_token") or env.get("TWITCH_REFRESH_TOKEN") or None,
                  env.get("TWITCH_CLIENT_SECRET") or None, token_file)


async def _get_user(session: aiohttp.ClientSession, base: str, tokens: Tokens, login: str | None) -> str:
    params = {"login": login} if login else {}
    status, body = await tokens.request(session, "GET", f"{base}/users", params=params)
    if status != 200:
        raise TwitchError(f"Helix users lookup: HTTP {status} {body.get('message', '')}".strip())
    data = body.get("data") or []
    if not data:
        raise TwitchError(f"no Twitch user {login!r}" if login else "the token belongs to no user")
    return str(data[0]["id"])


def subscriber(channel_login: str, client_id: str, token: str | Tokens, base: str = HELIX
               ) -> Callable[[str], Awaitable[str]]:
    """An async function that subscribes a WebSocket session to the channel's chat and
    returns the channel's broadcaster user ID. token is a plain access token, or a
    Tokens that can refresh itself."""
    tokens = token if isinstance(token, Tokens) else Tokens(client_id, token)
    ids: dict[str, str] = {}

    async def subscribe(session_id: str) -> str:
        async with aiohttp.ClientSession() as session:
            if "broadcaster" not in ids:
                broadcaster = await _get_user(session, base, tokens, channel_login)
                ids["reader"] = await _get_user(session, base, tokens, None)
                ids["broadcaster"] = broadcaster
            body = {"type": "channel.chat.message", "version": "1",
                    "condition": {"broadcaster_user_id": ids["broadcaster"], "user_id": ids["reader"]},
                    "transport": {"method": "websocket", "session_id": session_id}}
            status, reply = await tokens.request(session, "POST", f"{base}/eventsub/subscriptions", json=body)
            if status != 202:
                raise TwitchError(f"EventSub subscription: HTTP {status} {reply.get('message', '')}".strip())
        data = reply.get("data") or [{}]
        ids["subscription"] = str(data[0].get("id") or "")
        return ids["broadcaster"]

    async def unsubscribe() -> None:
        """End the subscription, so a shared connection stops carrying this channel."""
        if not ids.get("subscription"):
            return
        async with aiohttp.ClientSession() as session:
            status, reply = await tokens.request(session, "DELETE", f"{base}/eventsub/subscriptions",
                                                 params={"id": ids["subscription"]})
        if status not in (204, 404):
            raise TwitchError(f"EventSub unsubscribe: HTTP {status} {reply.get('message', '')}".strip())
        ids["subscription"] = ""

    subscribe.unsubscribe = unsubscribe
    return subscribe


def stream_checker(channel_login: str, tokens: Tokens, base: str = HELIX) -> Callable[[], Awaitable[dict | None]]:
    """An async function that asks Helix whether the channel is live: {"stream_id",
    "started_at"} for the broadcast on air, or None when it is offline. Used by the
    chat-only recorder to note each broadcast's start and to stop once it ends."""

    async def check() -> dict | None:
        async with aiohttp.ClientSession() as session:
            status, body = await tokens.request(session, "GET", f"{base}/streams",
                                                params={"user_login": channel_login, "type": "live"})
        if status != 200:
            raise TwitchError(f"Helix streams lookup: HTTP {status} {body.get('message', '')}".strip())
        data = [d for d in body.get("data") or [] if d.get("type", "live") == "live"]
        if not data:
            return None
        return {"stream_id": str(data[0]["id"]), "started_at": str(data[0]["started_at"])}

    return check


async def keep_valid(tokens: Tokens, stop: asyncio.Event, every_s: float = VALIDATE_EVERY_S) -> None:
    """Validate the token now and then every hour until stop is set. A failure is
    logged, not raised: the next Helix call refreshes or reports it."""
    async with aiohttp.ClientSession() as session:
        while not stop.is_set():
            try:
                await tokens.validate(session)
            except (TwitchError, aiohttp.ClientError, TimeoutError) as exc:
                log.error("Twitch token check failed: %s", exc)
            try:
                await asyncio.wait_for(stop.wait(), timeout=every_s)
            except TimeoutError:
                pass
