"""Local manual expiry metadata, never a key or remote lifecycle operation."""
from __future__ import annotations
import asyncio
from dataclasses import replace
from datetime import timedelta

from aiohttp.test_utils import TestClient, TestServer
from bot.miniapp.server import create_app
from bot.service import BotService
from core.permissions import AccessDenied
from database.models import Plan
from tests.base import A, B, Base
from tests.test_miniapp_server import TOKEN, signed_init_data


class TestKeyLifecycle(Base):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.START)
        self.give(B, Plan.START)
        self.a1=self.connect_test_account(A,"account-sensitive")
        self.a2=self.connect_test_account(A,"a-second")
        self.b1=self.connect_test_account(B,"b-one")
        self.scope(A).set_active_connection(self.a1)
        self.svc=object.__new__(BotService)
        self.svc.repo=self.repo
        self.svc.perms=self.perms
        self.svc.config=self.config
        self.svc.users=self.users

    def get(self,actor=A,cid=None):
        return asyncio.run(self.svc.miniapp_key_lifecycle(actor,self.a1 if cid is None else cid))

    def set(self,record,mode,expiry=None,actor=A,cid=None):
        payload={"generation":record["generation"],"revision":record["revision"],
                 "mode":mode,"expiry_date":expiry}
        return asyncio.run(self.svc.miniapp_key_lifecycle(actor,self.a1 if cid is None else cid,payload))

    def test_unknown_date_no_expiry_and_revision(self):
        initial=self.get()
        self.assertEqual(initial["mode"],"unknown")
        self.assertEqual(initial["revision"],0)
        self.assertIsNone(initial["days_remaining"])
        self.assertFalse(initial["actual_expiry_verified"])
        self.assertNotIn("account-sensitive",str(initial))
        self.assertNotIn("test-secret-ref",str(initial))
        saved=self.set(initial,"date","2026-12-05")
        self.assertEqual(saved["days_remaining"],4)
        self.assertEqual(saved["source"],"seller_note")
        self.assertEqual(saved["revision"],1)
        self.assertEqual(self.set(saved,"date","2026-12-05")["revision"],1)
        with self.assertRaisesRegex(ValueError,"stale_key_lifecycle"): self.set(initial,"no_expiry")
        no_expiry=self.set(saved,"no_expiry")
        self.assertEqual(no_expiry["mode"],"no_expiry")
        self.assertIsNone(no_expiry["days_remaining"])
        self.assertEqual(self.get(),no_expiry)
        with self.assertRaises(ValueError): self.set(no_expiry,"date","2026-02-30")

    def test_rotation_invalidates_old_metadata_and_dialog(self):
        saved=self.set(self.get(),"date","2026-12-05")
        scope=self.scope(A)
        old=scope.get_connection(self.a1)
        self.assertTrue(scope.replace_connection_credentials_ref(self.a1,old.credentials_ref,"new-opaque-ref",verified_id=old.playerok_account_id))
        current=self.get()
        self.assertEqual(current["mode"],"unknown")
        self.assertEqual(current["revision"],0)
        self.assertNotEqual(current["generation"],saved["generation"])
        with self.assertRaisesRegex(ValueError,"stale_key_generation"):
            self.set(saved,"no_expiry")
        self.assertEqual(self.set(current,"no_expiry")["mode"],"no_expiry")
        self.assertNotIn("new-opaque-ref",str(self.get()))

    def test_cross_store_team_expired_entitlement_and_disabled(self):
        with self.assertRaises(AccessDenied): self.get(A,self.a2)
        with self.assertRaises(AccessDenied): self.get(B,self.a1)
        actor=960123
        self.scope(A).team_member_add(actor,"operator")
        self.accept_team_invite(actor)
        with self.assertRaises(AccessDenied): self.get(actor)
        self.scope(A).set_connection_status(self.a1,"disabled")
        with self.assertRaises((AccessDenied,PermissionError)): self.get()
        self.scope(A).set_active_connection(self.a2)
        self.now += timedelta(days=31)
        with self.assertRaises(AccessDenied): self.get(A,self.a2)

    def test_malformed_previously_verified_identity_denied_without_metadata_write(self):
        shop = self.scope(A).get_connection(self.a1)
        for name, account, ref in (
            ("padded_account", " account-sensitive ", shop.credentials_ref),
            ("blank_account", " ", shop.credentials_ref),
            ("blank_ref", shop.playerok_account_id, " "),
        ):
            with self.subTest(name=name):
                with self.db.tx() as c:
                    c.execute("UPDATE playerok_connections SET playerok_account_id=?, encrypted_credentials_reference=? WHERE id=?",
                              (account, ref, self.a1))
                with self.assertRaises((AccessDenied, PermissionError)):
                    self.set(self.get(), "no_expiry")
                with self.db.tx(write=False) as c:
                    self.assertEqual(c.execute("SELECT count(*) FROM key_lifecycle_metadata").fetchone()[0], 0)
                with self.db.tx() as c:
                    c.execute("UPDATE playerok_connections SET playerok_account_id=?, encrypted_credentials_reference=? WHERE id=?",
                              (shop.playerok_account_id, shop.credentials_ref, self.a1))

    def test_manual_past_date_no_auto_mutation(self):
        saved=self.set(self.get(),"date","2026-11-30")
        self.assertEqual(saved["days_remaining"],-1)
        self.assertEqual(self.scope(A).get_connection(self.a1).status,"active")
        self.assertFalse(saved["actual_expiry_verified"])

    def test_signed_route_origin_and_stale_generation(self):
        async def run():
            config=replace(self.config,telegram_bot_token=TOKEN,mini_app_auth_max_age_seconds=3600)
            async with TestClient(TestServer(create_app(config,self.svc))) as client:
                path=f"/api/accounts/key-lifecycle?connection_id={self.a1}"
                headers={"Authorization":"tma "+signed_init_data(A),"Origin":str(client.make_url("/").origin())}
                response=await client.get(path,headers=headers)
                self.assertEqual(response.status,200)
                initial=await response.json()
                body={"connection_id":self.a1,"generation":initial["generation"],"revision":0,
                      "mode":"date","expiry_date":"2026-12-05"}
                denied=await client.post("/api/accounts/key-lifecycle",headers={**headers,"Origin":"https://foreign.invalid"},json=body)
                self.assertEqual(denied.status,403)
                result=await client.post("/api/accounts/key-lifecycle",headers=headers,json=body)
                self.assertEqual(result.status,200)
                self.assertEqual((await result.json())["revision"],1)
                self.assertEqual((await client.get(path+"&connection_id=2",headers=headers)).status,400)
                self.assertEqual((await client.get(path,headers={"Authorization":"tma "+signed_init_data(B)})).status,403)
                self.assertGreaterEqual((await client.get(path)).status,400)
        asyncio.run(run())

    def test_upgrade_from_060_preserves_connections_and_starts_unknown(self):
        before = self.scope(A).list_connections()
        with self.db.tx() as conn:
            conn.execute("DROP TABLE key_lifecycle_metadata")
            conn.execute("DELETE FROM schema_migrations WHERE version='061_key_lifecycle'")
        self.assertEqual(self.db.migrate(),["061_key_lifecycle"])
        self.assertEqual(self.db.migrate(),[])
        self.assertEqual(self.scope(A).list_connections(),before)
        self.assertEqual(self.get()["mode"],"unknown")
        self.assertEqual(self.db.integrity_problems(),[])

    def test_rotation_during_snapshot_does_not_return_old_metadata(self):
        from unittest.mock import patch
        self.set(self.get(),"date","2026-12-05")
        cls=type(self.scope(A)); original=cls.key_lifecycle_read
        changed=False
        def rotate(scope,*args):
            nonlocal changed
            record=original(scope,*args)
            if not changed:
                changed=True
                row=scope.get_connection(self.a1)
                scope.replace_connection_credentials_ref(self.a1,row.credentials_ref,"mid-read-ref",verified_id=row.playerok_account_id)
            return record
        with patch.object(cls,"key_lifecycle_read",rotate):
            with self.assertRaises(AccessDenied): self.get()
        self.assertEqual(self.get()["mode"],"unknown")
