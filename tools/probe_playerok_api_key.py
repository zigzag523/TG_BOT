"""Probe PlayerokAPI 0.5.0 API-key auth without a live account.

The project currently pins PlayerokAPI==0.3.0, which has no api_key support.
Run this probe in an isolated 0.5.0 environment:

    uv venv /tmp/plk500-venv
    uv pip install --python /tmp/plk500-venv/bin/python 'PlayerokAPI==0.5.0' httpx
    /tmp/plk500-venv/bin/python tools/probe_playerok_api_key.py

It uses httpx.MockTransport, so no network and no real key are required.
The fake key is never sent outside the process.
"""
from __future__ import annotations

import asyncio
import importlib.metadata as md
import os
import warnings
from urllib.parse import urlsplit

import httpx
from PlayerokAPI import Account

FAKE_KEY = "plk_probe_0123456789abcdef"
LEGACY_TOKEN = f"legacy_probe_{os.urandom(8).hex()}"


def installed_version() -> str:
    try:
        return md.version("PlayerokAPI")
    except md.PackageNotFoundError:
        return "not installed"


def major_minor(version: str) -> tuple[int, int]:
    parts = version.split(".")[:2]
    try:
        return int(parts[0]), int(parts[1])
    except (ValueError, IndexError):
        return 0, 0


async def check(label: str, factory, *, expect_legacy: bool = False) -> bool:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        # A minimal body is enough to observe the auth header and URL; the SDK
        # may then fail while parsing the profile, which is not the probe's goal.
        return httpx.Response(200, json={})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    account = factory(client)
    error: BaseException | None = None
    try:
        await account.get_me()
    except Exception as exc:  # noqa: BLE001 - probe reports the first observed error
        error = exc
    finally:
        await account.aclose()

    if not seen:
        print(f"FAIL {label}: no request was made")
        return False

    request = seen[0]
    url = str(request.url)
    auth = request.headers.get("authorization", "")
    host = urlsplit(url).netloc
    print(f"{label}:")
    print(f"  request: {request.method} {url}")
    print(f"  auth:    {'Bearer ' + auth.split(' ', 1)[1][:12] + '...' if auth.startswith('Bearer ') else auth or '<none>'}")

    checks = [
        ("public API v2 host", host == "public-api.playerok.com"),
        ("v2 viewer path", "/v2/" in url and "/viewer" in url),
        ("Bearer credential", auth == f"Bearer {FAKE_KEY if not expect_legacy else LEGACY_TOKEN}"),
    ]
    if expect_legacy:
        checks.append(("legacy token accepted", True))
    else:
        checks.append(("api_key accepted", True))

    ok = all(passed for _, passed in checks)
    for name, passed in checks:
        print(f"  {'OK  ' if passed else 'FAIL'} {name}")
    if error is not None:
        print(f"  note: SDK error after request: {type(error).__name__}: {error}")
    return ok


async def main() -> int:
    version = installed_version()
    print(f"PlayerokAPI {version}")
    if major_minor(version) < (0, 5):
        print("This probe targets 0.5.0+; 0.3.0 has no api_key support.")
        print("Create an isolated venv and install PlayerokAPI==0.5.0, then rerun.")
        return 2

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        api_ok = await check(
            "api_key",
            lambda client: Account(api_key=FAKE_KEY, client=client),
        )
        legacy_ok = await check(
            "legacy token (compatibility)",
            lambda client: Account(token=LEGACY_TOKEN, client=client),
            expect_legacy=True,
        )

    print()
    if api_ok:
        print("RESULT: 0.5.0 sends plk_ as Bearer to the public API v2 viewer endpoint.")
    else:
        print("RESULT: API-key probe failed; inspect the request/SDK version.")
    if legacy_ok:
        print("RESULT: legacy token still accepted by 0.5.0 (deprecated, not a long-term plan).")
    else:
        print("RESULT: legacy token was not accepted in this probe; plan the cut-off.")
    return 0 if api_ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))