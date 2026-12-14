"""Twitch Helix calls the chat recorder needs: look up a channel's user ID and subscribe
an EventSub WebSocket session to channel.chat.message.

Needs a Twitch developer app's client ID and a user access token for the account the
recorder reads chat as (scope user:read:chat). Both come from the environment
(TWITCH_CLIENT_ID, TWITCH_USER_TOKEN) and are never written to disk or logged.

Written against Twitch's documented API but not yet run against Twitch itself: that
needs the developer app and token from the plan's "What needs you" list. The tests
run it against a local stand-in for Helix.
"""
from __future__ import annotations

import os
from collections.abc import Awaitable, Callable

import aiohttp

HELIX = "https://api.twitch.tv/helix"
EVENTSUB_WS = "wss://eventsub.wss.twitch.tv/ws"


class TwitchError(RuntimeError):
    pass


def credentials() -> tuple[str, str]:
    client_id, token = os.environ.get("TWITCH_CLIENT_ID"), os.environ.get("TWITCH_USER_TOKEN")
    if not client_id or not token:
        raise TwitchError("set TWITCH_CLIENT_ID and TWITCH_USER_TOKEN to record Twitch chat")
    return client_id, token


def _headers(client_id: str, token: str) -> dict:
    return {"Client-Id": client_id, "Authorization": f"Bearer {token}"}


async def _get_user(session: aiohttp.ClientSession, base: str, headers: dict, login: str | None) -> str:
    params = {"login": login} if login else {}
    async with session.get(f"{base}/users", headers=headers, params=params) as resp:
        body = await resp.json(content_type=None)
        if resp.status != 200:
            raise TwitchError(f"Helix users lookup: HTTP {resp.status} {body.get('message', '')}".strip())
    data = body.get("data") or []
    if not data:
        raise TwitchError(f"no Twitch user {login!r}" if login else "the token belongs to no user")
    return str(data[0]["id"])


def subscriber(channel_login: str, client_id: str, token: str, base: str = HELIX
               ) -> Callable[[str], Awaitable[None]]:
    """An async function that subscribes a WebSocket session to the channel's chat."""
    headers = _headers(client_id, token)

    async def subscribe(session_id: str) -> None:
        async with aiohttp.ClientSession() as session:
            broadcaster = await _get_user(session, base, headers, channel_login)
            reader = await _get_user(session, base, headers, None)
            body = {"type": "channel.chat.message", "version": "1",
                    "condition": {"broadcaster_user_id": broadcaster, "user_id": reader},
                    "transport": {"method": "websocket", "session_id": session_id}}
            async with session.post(f"{base}/eventsub/subscriptions", headers=headers, json=body) as resp:
                if resp.status != 202:
                    detail = (await resp.json(content_type=None)).get("message", "")
                    raise TwitchError(f"EventSub subscription: HTTP {resp.status} {detail}".strip())
    return subscribe
