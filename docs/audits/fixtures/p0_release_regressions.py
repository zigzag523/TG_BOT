"""Explicit OFFLINE expected-RED P0 release probes for the 31 Dec staging snapshot.

Run this file explicitly with pytest; its filename deliberately does not match
normal test discovery until each probe is moved into the corresponding fixed
production regression suite. No real credentials, HTTP seller calls, Telegram
messages, spending or production DB. All transport methods below are fake.

    PA_MOCK_MODE=1 python -m pytest -q docs/audits/fixtures/p0_release_regressions.py

A passing probe requires the safety behavior, not merely an exception after a
fake write. These probes are designed to be adapted to the eventual exact
policy/port contract; don't merge the failing tests into default CI prematurely.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from bot.service import BotService
from bot.miniapp.server import MiniAppJobManager, create_app
from config import Config
from core.connections import ClientError
from core.permissions import AccessDenied, Feature
from database.models import Plan
from modules.deal_deadlines import build_deadline_snapshot
from playerok.client import PlayerokClient
from playerok.listener import ingest_deal
from tests import test_delivery_claim_proof as delivery_proofs
from tests import test_miniapp_server as http_fixture
from tests import base as fixture


@pytest.mark.parametrize("change", ["grant_revoked", "account_reassigned"])
def test_delivery_current_account_and_grant_before_send(change):
    """#29/#31: final awaited get_deal must not admit stale grant/account."""
    f = delivery_proofs.DeliveryProofTests("test_static_pending_with_exact_template")
    f.setUp()
    try:
        async def changed(_deal_id):
            if change == "grant_revoked":
                with f.db.tx() as c:
                    c.execute("UPDATE subscriptions SET enabled_features='[]' WHERE user_id=?", (f.uid,))
                with pytest.raises(AccessDenied):
                    f.perms.authorize(fixture.A, Feature.AUTO_DELIVERY)
            else:
                assert f.ctx.scope.set_connection_status(f.cid, "active", "replacement-fixture-account")
            return f.deal

        f.client.get_deal.side_effect = changed
        try:
            asyncio.run(f.delivery.handle(f.ctx, f.client, f.deal))
        except (AccessDenied, PermissionError):
            pass
        # A rejected operation cannot send, even if it subsequently reports an error.
        assert f.client.send_message.await_count == 0
        row = f.current()
        assert row is None or row["status"] not in ("sent", "sending")
    finally:
        f.doCleanups()


def test_consented_quote_drift_cannot_trigger_fake_promotion():
    """#39/#51: preview=25, service confirm=25, adapter re-read=55."""
    async def run():
        f = fixture.Base(); f.setUp()
        try:
            f.give(fixture.A, Plan.ULTRA)
            connection = f.connect_test_account(fixture.A, "fixture-shop")
            ctx = f.perms.authorize(fixture.A, Feature.EDIT_ITEMS).for_connection(connection)
            player = object.__new__(PlayerokClient)
            quotes, writes, priority = iter(["25", "25", "55"]), [], ["DEFAULT"]
            identifier = "00000000-0000-0000-0000-000000000001"
            option = "00000000-0000-0000-0000-000000000002"

            async def get_item(item_id):
                return {"id":item_id,"name":"synthetic","status":"APPROVED","priority":priority[0]}
            async def options(_item_id):
                return {"options":[{"id":option,"price":next(quotes),"is_free":False,"type":"PREMIUM"}],
                        "purchase_available":True}
            async def balance(): return {"available":"100"}
            async def promote(item_id, **kw):
                writes.append((item_id, kw)); priority[0] = "PREMIUM"; return None
            async def fake_api(method, *args, **kw):
                kw.pop("retry_on_rate_limit",None)
                return await method(*args, **kw)

            player._account=SimpleNamespace(items=SimpleNamespace(promote=promote))
            player.get_item=get_item; player.get_promotion_options=options
            player.get_balance=balance; player._api_call=fake_api
            service=object.__new__(BotService); service._miniapp_promotion_pending={}
            service.config=f.config;service.repo=f.repo;service.perms=f.perms;service.users=f.users
            async def api(*_args): return ctx,connection,player
            service._api=api
            try:
                preview=await service.miniapp_promotion_preview(fixture.A,identifier,option)
                if preview.get("ready") is True:
                    await service.miniapp_promotion_purchase(fixture.A,identifier,preview["confirmation_token"],"a"*32)
            except (ClientError, ValueError, PermissionError):
                pass
            assert writes == [], "No irreversible request without proven atomic consented cap"
        finally:
            f.doCleanups()
    asyncio.run(run())


@pytest.mark.parametrize("keep_in_sale",[True,False])
def test_publish_never_accepts_unproven_paid_status_or_keep_in_sale(keep_in_sale):
    """#39/#51: fake non-free status and keepInSale must not mutate."""
    async def run():
        player=object.__new__(PlayerokClient);writes=[]
        status_id="00000000-0000-0000-0000-000000000003"
        async def item(i):return {"id":i,"status":"DRAFT","name":"fixture"}
        async def options(_i):return {"options":[{"id":status_id,"price":"50","is_free":False}]}
        async def no_free(*_args,**_kwargs):return None
        async def update(i,changes):writes.append(("update",i,changes))
        async def publish(i,**kw):writes.append(("publish",i,kw))
        async def fake_api(method,*args,**kw):
            kw.pop("retry_on_rate_limit",None);return await method(*args,**kw)
        player.get_item=item;player.get_promotion_options=options;player.free_priority_status=no_free
        player._account=SimpleNamespace(items=SimpleNamespace(update=update,publish=publish))
        player._api_call=fake_api
        try:
            await player.publish_item("00000000-0000-0000-0000-000000000001",status_id,keep_in_sale=keep_in_sale)
        except (ClientError,ValueError,PermissionError):
            pass
        assert writes == [], "Unproved free status or recurring cost must not be written"
    asyncio.run(run())


@pytest.mark.parametrize("route",["single","bulk"])
def test_unproven_paid_http_routes_deny_before_job_replay(route):
    """#39/#51: even a prior succeeded replay must not be returned as new permission."""
    async def run():
        from aiohttp.test_utils import TestClient, TestServer
        config=Config(db_path=":memory:",owner_telegram_id=1,license_pepper="p"*32,
                      telegram_bot_token=http_fixture.TOKEN,mini_app_auth_max_age_seconds=3600)
        service=http_fixture.FakeService()
        async with TestClient(TestServer(create_app(config,service))) as client:
            headers={"Authorization":"tma "+http_fixture.signed_init_data(777),"Origin":str(client.make_url("/").origin())}
            body={"confirmation_token":"a"*32,"request_id":"r"*32}
            if route=="single":path="/api/items/fixture-item/promotion/purchase"
            else:
                path="/api/items/promotion/bulk/confirm";body["priority_status_id"]="fixture-premium"
            with patch.object(MiniAppJobManager,"start",return_value={"job_id":"fixture-old","status":"succeeded"}) as start:
                response=await client.post(path,headers=headers,json=body)
                # No job start, even if the fake manager would replay success.
                assert start.call_count == 0
                assert response.status in (400,403,409,422,503)
    asyncio.run(run())


def test_paid_completed_at_fallback_is_not_verified_payment():
    """#45/#49: lack of source for completed_at cannot certify a real deadline."""
    f=fixture.Base();f.setUp()
    try:
        f.give(fixture.A,Plan.ULTRA);cid=f.connect_test_account(fixture.A,"fixture-shop")
        scope=f.scope(fixture.A).bind(cid)
        ingest_deal(scope,{"direction":"OUT","id":"fixture-order","status":"PAID",
                           "item_name":"fixture","item_price":100,"item_id":"fixture-item",
                           "completed_at":"2026-12-01T11:00:00Z"})
        rows=scope.deadline_deals()
        assert not any(row.get("paid_at_verified") for row in rows)
        snapshot=build_deadline_snapshot(rows,now=f.now)
        assert not any(row.get("deal_id")=="fixture-order" for row in snapshot["items"])
    finally:
        f.doCleanups()


def test_team_actor_without_store_grant_cannot_change_owner_selection():
    """#44: existing global operator role is not a store grant or owner selector."""
    f=fixture.Base();f.setUp()
    try:
        f.give(fixture.A,Plan.ULTRA)
        first=f.connect_test_account(fixture.A,"fixture-first");second=f.connect_test_account(fixture.A,"fixture-second")
        assert f.scope(fixture.A).set_active_connection(first)
        actor=977812;f.scope(fixture.A).team_member_add(actor,"operator");f.accept_team_invite(actor)
        service=object.__new__(BotService);service.repo=f.repo;service.perms=f.perms;service.users=f.users;service.config=f.config
        try:
            service.miniapp_switch_connection(actor,second)
        except (AccessDenied,PermissionError,ValueError):
            pass
        assert f.scope(fixture.A).connection_id == first
    finally:
        f.doCleanups()
