"""Read-only operator check. Run python -m tools.smoke_playerok_live in a private terminal."""
import asyncio
import getpass
import json
import logging
import sys
import warnings

from core.connections import ClientAuthError, ClientForbidden, ClientRateLimited
from playerok.client import PlayerokClientFactory

PROBES = ("whoami", "profile", "balance", "items", "deals", "chats", "transactions")
QUERIES = {"viewer", "viewerBalance", "MyItemsWithMetrics", "Items", "DealsWithUpdatedAt",
           "DealWithUpdatedAt", "Chats", "Transactions"}
ERRORS = {"401": "auth_401", "403": "permission_403", "429": "rate_limit_429",
          "UNAUTHENTICATED": "auth_401", "UNAUTHORIZED": "auth_401",
          "FORBIDDEN": "permission_403", "ACCESS_DENIED": "permission_403",
          "TOO_MANY_REQUESTS": "rate_limit_429", "RATE_LIMITED": "rate_limit_429"}


class ReadGuard:
    """Latch failures below adapter fallbacks, including deals -> chats on 403."""
    remaining = 12
    failure = None

    async def before(self, request):
        if self.failure:
            raise RuntimeError()
        body = json.loads(request.content)
        if (request.method != "POST" or str(request.url) != "https://public-api.playerok.com/v2/graphql"
                or body.get("operationName") not in QUERIES
                or not body.get("query", "").lstrip().startswith("query ")):
            self.failure = "blocked_request"
        elif not self.remaining:
            self.failure = "request_limit"
        if self.failure:
            raise RuntimeError()
        self.remaining -= 1

    async def after(self, response):
        if response.status_code != 200:
            self.failure = ERRORS.get(str(response.status_code), "http_error")
            return
        await response.aread()
        for error in response.json().get("errors") or []:
            ext = error.get("extensions") or {}
            for value in (ext.get("code"), ext.get("status"), ext.get("statusCode")):
                if str(value) in ERRORS:
                    self.failure = ERRORS[str(value)]
                    return
            self.failure = "graphql_error"


def skip(names, reason):
    for name in names:
        print("SKIP", name, reason)
    return 2


async def run(key):
    guard = ReadGuard()
    client = None
    index = 0
    try:
        client = await PlayerokClientFactory(min_request_interval=1, read_retry_attempts=1).create(key)
        hooks = client._account.http.client.event_hooks
        hooks["request"].append(guard.before)
        hooks["response"].append(guard.after)
        checks = (client.whoami, client.get_account_snapshot, client.get_balance,
                  lambda: client.list_my_items(None, None, first=1),
                  lambda: client.list_my_deals(first=1), lambda: client.list_chats(first=1),
                  lambda: client.list_transactions(first=1))
        for index, check in enumerate(checks):
            result = await asyncio.wait_for(check(), timeout=30)
            if index == 0:
                seller = result
                valid = bool(seller)
            elif index == 1:
                valid = result.get("id") == seller
            elif index == 2:
                valid = result.get("available") is not None
            else:
                valid = isinstance(result.get("items"), list)
            if guard.failure or not valid:
                guard.failure = guard.failure or "invalid_result"
                break
            print("PASS", PROBES[index], flush=True)
    except Exception as error:
        category = "adapter_or_network"
        if isinstance(error, ClientAuthError):
            category = "auth"
        elif isinstance(error, ClientForbidden):
            category = "permission"
        elif isinstance(error, ClientRateLimited):
            category = "rate_limit"
        elif isinstance(error, TimeoutError):
            category = "timeout"
        guard.failure = guard.failure or category
    finally:
        if client is not None:
            await client.close()
    if guard.failure:
        print("FAIL", PROBES[index], guard.failure)
        skip(PROBES[index + 1:], "previous_failure")
        return 1
    return 0


def main():
    if len(sys.argv) != 1 or not sys.stdin.isatty():
        return skip(PROBES, "private_tty_required_no_arguments")
    try:
        with warnings.catch_warnings():
            # getpass warns immediately before it would fall back to echoed input.
            warnings.simplefilter("error", getpass.GetPassWarning)
            key = getpass.getpass("Test Playerok API key (hidden): ").strip()
    except (getpass.GetPassWarning, OSError, EOFError, KeyboardInterrupt):
        return skip(PROBES, "hidden_input_unavailable")
    if not key:
        return skip(PROBES, "missing_key")
    previous = logging.root.manager.disable
    try:
        logging.disable(logging.CRITICAL)
        return asyncio.run(run(key))
    except (Exception, KeyboardInterrupt, asyncio.CancelledError):
        print("FAIL", "session", "interrupted_or_cleanup")
        return 1
    finally:
        logging.disable(previous)


if __name__ == "__main__":
    sys.exit(main())
