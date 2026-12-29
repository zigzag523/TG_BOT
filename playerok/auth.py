"""API keys only. Legacy cookie and session records require explicit replacement."""
from __future__ import annotations

from core.connections import ClientAuthError


def api_key_from_secret(secret: str) -> str:
    if (not isinstance(secret, str) or not secret.startswith("plk_")
            or not 4 < len(secret) <= 1024 or not secret.isascii()
            or not secret.isprintable() or " " in secret):
        raise ClientAuthError("Нужен API-ключ Playerok (plk_…).")
    return secret


def secure_subscriptions(account) -> None:
    """0.6.1 sends the key after the WS handshake, so reject redirects before connection_init."""
    import asyncio
    import json

    from PlayerokAPI.common import WS_URL
    from PlayerokAPI.transport.ws import WebSocketTransport
    from websockets.asyncio.client import connect

    from core.connections import ClientTransientError

    class DirectConnection(connect):
        def process_redirect(self, exc):
            return exc

    class PublicSubscriptions(WebSocketTransport):
        async def _connect(self):
            # Keep the SDK reader, subscription registry and reconnect loop.
            # Verify the final request too, before constructing the bearer payload.
            conn = await DirectConnection(
                WS_URL, origin="https://playerok.com", subprotocols=["graphql-transport-ws"],
                user_agent_header=account.http.client.headers.get("User-Agent"),
                ping_interval=25, ping_timeout=25, max_size=8 * 1024 * 1024,
            )
            try:
                if (conn.request.headers["Host"] != "public-api.playerok.com"
                        or conn.request.path != "/v2/graphql"):
                    raise ClientAuthError("Неверный адрес подписки Playerok.")
                await conn.send(json.dumps({"type": "connection_init", "payload": self._init_params()}))
                ack = json.loads(await asyncio.wait_for(conn.recv(), 10))
                if ack.get("type") != "connection_ack":
                    raise ClientTransientError("Playerok не подтвердил подписку.")
            except BaseException:
                await conn.close()
                raise
            self._conn = conn
            self._reader = asyncio.create_task(self._read_loop(conn), name="playerok-ws-reader")

    account.ws = PublicSubscriptions(account.http)
