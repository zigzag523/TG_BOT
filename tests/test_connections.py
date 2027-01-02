import asyncio
import sqlite3
import unittest
from datetime import timedelta
from pathlib import Path

from cryptography.fernet import Fernet

from config import Config
from core.connections import (ClientAuthError, ClientRateLimited, ClientTransientError, ConnectionManager,
                              ConnectionNotFound)
from core.permissions import AccessDenied, Feature
from core.secret_store import EncryptedFileSecretStore, SecretNotFound, SecretOwnershipError
from database.models import Plan
from database.repository import ConnectionConflictError

from tests.base import A, B, Base


class FakeClient:
    def __init__(self, creds):
        self.creds, self.closed = creds, False

    async def whoami(self):
        return "acc-" + self.creds

    async def close(self):
        self.closed = True


class FakeFactory:
    def __init__(self):
        self.calls, self.script, self.clients, self.hang = [], {}, [], False
        self.attach_session_callback = False

    async def create(self, creds):
        self.calls.append(creds)
        if self.hang:
            await asyncio.sleep(10)
        queue = self.script.get(creds)
        if queue:
            error = queue.pop(0)
            if error:
                raise error
        client = FakeClient(creds)
        if self.attach_session_callback:
            client.set_session_persist_callback = lambda callback: setattr(client, "persist_session", callback)
        self.clients.append(client)
        return client


class TestConnections(Base, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        Base.setUp(self)
        self.give(A, Plan.PRO, 30)
        self.give(B, Plan.PRO, 60)
        self.secrets = EncryptedFileSecretStore(Path(self.tmp.name) / "secrets", Fernet.generate_key().decode())
        self.factory, self.sleeps = FakeFactory(), []

        async def fake_sleep(seconds):
            self.sleeps.append(seconds)

        self.mgr = ConnectionManager(self.repo, self.secrets, self.factory, self.config, sleep=fake_sleep)
        self.ctx_a = self.perms.authorize(A, Feature.ITEMS_LIST)
        self.ctx_b = self.perms.authorize(B, Feature.ITEMS_LIST)
        self.ca = self.ctx_a.scope.get_connection(self.mgr.add_connection(self.ctx_a, "tokA"))
        self.cb = self.ctx_b.scope.get_connection(self.mgr.add_connection(self.ctx_b, "tokB"))
        self.ref_a, self.ref_b = self.ca.credentials_ref, self.cb.credentials_ref

    def repoint(self, connection_id, ref):
        """Имитация подмены ссылки в БД (для проверки защиты в глубину)."""
        conn = sqlite3.connect(self.db.path)
        conn.execute("UPDATE playerok_connections SET encrypted_credentials_reference = ? WHERE id = ?",
                     (ref, connection_id))
        conn.commit()
        conn.close()

    async def asyncSetUp(self):
        pass

    async def test_connect_denies_user_without_active_subscription(self):
        telegram_id = 3003
        self.users.register(telegram_id)
        ctx = self.perms.authorize_basic(telegram_id)
        connection_id = await self.mgr.add_connection_async(ctx, "no-subscription-token")

        with self.assertRaises(AccessDenied):
            await self.mgr.connect(ctx, connection_id)

        self.assertEqual(self.factory.calls, [])
        self.assertTrue(any(row["operation"] == "connect" and row["result"] == "denied"
                            for row in ctx.scope.list_logs()))

    async def test_each_user_gets_own_client_from_own_secret(self):
        ca = await self.mgr.get_client(self.ctx_a)
        cb = await self.mgr.get_client(self.ctx_b)
        self.assertEqual((ca.creds, cb.creds), ("tokA", "tokB"))
        self.assertIsNot(ca, cb)
        self.assertEqual(self.ctx_a.scope.get_connection(self.ca.id).playerok_account_id, "acc-tokA")
        self.assertEqual(self.ctx_b.scope.get_connection(self.cb.id).playerok_account_id, "acc-tokB")

    async def test_verified_reference_rotates_atomically(self):
        client = await self.mgr.connect(self.ctx_a, self.ca.id)
        await self.mgr.verify_and_save(self.ctx_a, client.creds, self.ca.id)
        updated = self.ctx_a.scope.get_connection(self.ca.id)
        self.assertNotEqual(updated.credentials_ref, self.ref_a)
        self.assertEqual(self.secrets.get(updated.credentials_ref, self.ctx_a.user_id), client.creds)
        with self.assertRaises(SecretNotFound):
            self.secrets.get(self.ref_a, self.ctx_a.user_id)

    async def test_refreshed_session_reference_cannot_be_changed_cross_user(self):
        new_ref = self.secrets.put(self.ctx_a.user_id, "rotated-token")
        self.assertFalse(self.ctx_b.scope.replace_connection_credentials_ref(
            self.ca.id, self.ref_a, new_ref
        ))
        self.assertEqual(self.ctx_a.scope.get_connection(self.ca.id).credentials_ref, self.ref_a)

    async def test_user_cannot_reach_foreign_connection(self):
        await self.mgr.connect(self.ctx_a, self.ca.id)
        calls_before = list(self.factory.calls)
        self.assertFalse(await self.mgr.on_auth_error(self.ctx_b, self.ca.id, source_client=self.factory.clients[0]))
        for action in (self.mgr.connect, self.mgr.reconnect, self.mgr.check,
                       self.mgr.disconnect, self.mgr.get_client):
            with self.assertRaises(ConnectionNotFound):
                await action(self.ctx_b, self.ca.id)
        self.assertEqual(self.factory.calls, calls_before)           # фабрика не вызывалась
        self.assertEqual(self.secrets.get(self.ref_a, self.ctx_a.user_id), "tokA")   # секрет A цел
        self.assertFalse(self.factory.clients[0].closed)             # клиент A не закрыт
        self.assertEqual(self.ctx_a.scope.get_connection(self.ca.id).status, "active")

    async def test_auth_failure_of_one_user_does_not_touch_other(self):
        await self.mgr.connect(self.ctx_b, self.cb.id)
        self.factory.script["tokA"] = [ClientAuthError()]
        with self.assertRaises(ClientAuthError):
            await self.mgr.connect(self.ctx_a, self.ca.id)
        self.assertEqual(self.ctx_a.scope.get_connection(self.ca.id).status, "auth_failed")
        self.assertEqual(self.ctx_b.scope.get_connection(self.cb.id).status, "active")
        self.assertFalse(self.factory.clients[0].closed)
        self.assertEqual((await self.mgr.get_client(self.ctx_b)).creds, "tokB")

    async def test_on_auth_error_closes_only_that_client(self):
        ca = await self.mgr.connect(self.ctx_a, self.ca.id)
        cb = await self.mgr.connect(self.ctx_b, self.cb.id)
        await self.mgr.on_auth_error(self.ctx_a, self.ca.id, source_client=ca)
        self.assertTrue(ca.closed)
        self.assertFalse(cb.closed)
        self.assertEqual(self.ctx_a.scope.get_connection(self.ca.id).status, "auth_failed")

    async def test_delayed_old_auth_error_cannot_invalidate_new_verified_client(self):
        old = await self.mgr.connect(self.ctx_a, self.ca.id)
        started, finish = asyncio.Event(), asyncio.Event()
        async def delayed_auth():
            started.set()
            await finish.wait()
            raise ClientAuthError("synthetic rejected old key")
        old.whoami = delayed_auth
        checking = asyncio.create_task(self.mgr.check(self.ctx_a, self.ca.id))
        await asyncio.wait_for(started.wait(), 2)
        await self.mgr.verify_and_save(self.ctx_a, "tokA", self.ca.id)
        new = self.factory.clients[-1]
        self.assertIsNot(old, new)
        finish.set()
        self.assertFalse(await checking)
        self.assertFalse(new.closed)
        self.assertEqual(self.ctx_a.scope.get_connection(self.ca.id).status, "active")
        self.assertFalse(await self.mgr.on_source_auth_error(self.ctx_a, old))
        self.assertFalse(await self.mgr.on_source_auth_error(self.ctx_b, new))
        self.assertFalse(await self.mgr.on_source_auth_error(self.ctx_a, None))
        self.assertTrue(await self.mgr.on_source_auth_error(self.ctx_a, new))
        self.assertTrue(new.closed)
        self.assertEqual(self.ctx_a.scope.get_connection(self.ca.id).status, "auth_failed")

    async def test_same_playerok_account_cannot_serve_two_users(self):
        await self.mgr.connect(self.ctx_a, self.ca.id)
        self.repoint(self.cb.id, self.secrets.put(self.ctx_b.user_id, "tokA"))   # у B секрет от того же аккаунта
        with self.assertRaises(ConnectionConflictError):
            await self.mgr.connect(self.ctx_b, self.cb.id)
        self.assertEqual(self.ctx_b.scope.get_connection(self.cb.id).status, "error")
        self.assertEqual(self.ctx_a.scope.get_connection(self.ca.id).status, "active")
        self.assertTrue(self.factory.clients[-1].closed)             # лишний клиент закрыт

    async def test_disconnect_removes_only_own_secret(self):
        ca = await self.mgr.connect(self.ctx_a, self.ca.id)
        cb = await self.mgr.connect(self.ctx_b, self.cb.id)
        await self.mgr.disconnect(self.ctx_a, self.ca.id)
        self.assertTrue(ca.closed)
        self.assertFalse(cb.closed)
        with self.assertRaises(SecretNotFound):
            self.secrets.get(self.ref_a, self.ctx_a.user_id)
        self.assertEqual(self.secrets.get(self.ref_b, self.ctx_b.user_id), "tokB")
        row = self.ctx_a.scope.get_connection(self.ca.id)
        self.assertEqual((row.status, row.credentials_ref), ("disabled", None))
        with self.assertRaises(ConnectionNotFound):
            await self.mgr.connect(self.ctx_a, self.ca.id)
        await self.mgr.add_connection_async(self.ctx_a, "tokA2")                 # слот освободился

    async def test_transient_errors_retry_with_backoff(self):
        self.factory.script["tokA"] = [ClientTransientError(), ClientTransientError()]
        client = await self.mgr.connect(self.ctx_a, self.ca.id)
        self.assertEqual(client.creds, "tokA")
        self.assertEqual(self.sleeps, [1, 2])
        self.assertEqual(self.factory.calls.count("tokA"), 3)

    async def test_transient_exhausted_sets_error(self):
        self.factory.script["tokA"] = [ClientTransientError()] * 5
        with self.assertRaises(ClientTransientError):
            await self.mgr.connect(self.ctx_a, self.ca.id)
        self.assertEqual(self.factory.calls.count("tokA"), self.config.connect_retries)
        self.assertEqual(self.ctx_a.scope.get_connection(self.ca.id).status, "error")
        self.assertEqual(self.ctx_b.scope.get_connection(self.cb.id).status, "pending")

    async def test_unexpected_factory_error_sets_error_and_closes(self):
        self.factory.script["tokA"] = [KeyError("странный сбой tokA")]
        with self.assertRaises(KeyError):
            await self.mgr.connect(self.ctx_a, self.ca.id)
        self.assertEqual(self.ctx_a.scope.get_connection(self.ca.id).status, "error")
        self.assertEqual(self.factory.calls.count("tokA"), 1)          # не повторяется
        self.assertNotIn("tokA", " ".join(l["details"] for l in self.ctx_a.scope.list_logs()))

    async def test_rate_limit_is_not_retried(self):
        self.factory.script["tokA"] = [ClientRateLimited()]
        with self.assertRaises(ClientRateLimited):
            await self.mgr.connect(self.ctx_a, self.ca.id)
        self.assertEqual(self.factory.calls.count("tokA"), 1)
        self.assertEqual(self.sleeps, [])

    async def test_timeout_is_enforced(self):
        cfg = Config(db_path=self.db.path, owner_telegram_id=1, license_pepper="p" * 32,
                     connect_timeout_seconds=0.05, connect_retries=2)

        async def fake_sleep(s):
            self.sleeps.append(s)

        mgr = ConnectionManager(self.repo, self.secrets, self.factory, cfg, sleep=fake_sleep)
        self.factory.hang = True
        with self.assertRaises(ClientTransientError):
            await mgr.connect(self.ctx_a, self.ca.id)
        self.assertEqual(self.factory.calls.count("tokA"), 2)

    async def test_sweep_closes_only_expired_users(self):
        ca = await self.mgr.connect(self.ctx_a, self.ca.id)          # подписка A — 30 дней
        cb = await self.mgr.connect(self.ctx_b, self.cb.id)          # подписка B — 60 дней
        self.now += timedelta(days=31)
        closed = await self.mgr.sweep(self.perms)
        self.assertEqual(closed, [self.ctx_a.user_id])
        self.assertTrue(ca.closed)
        self.assertFalse(cb.closed)

    async def test_concurrent_connects_create_one_client_per_connection(self):
        results = await asyncio.gather(*[self.mgr.connect(self.ctx_a, self.ca.id) for _ in range(10)],
                                       *[self.mgr.connect(self.ctx_b, self.cb.id) for _ in range(10)])
        self.assertEqual(self.factory.calls.count("tokA"), 1)
        self.assertEqual(self.factory.calls.count("tokB"), 1)
        self.assertTrue(all(r.creds == "tokA" for r in results[:10]))
        self.assertTrue(all(r.creds == "tokB" for r in results[10:]))

    async def test_reconnect_replaces_client(self):
        old = await self.mgr.connect(self.ctx_a, self.ca.id)
        new = await self.mgr.reconnect(self.ctx_a, self.ca.id)
        self.assertTrue(old.closed)
        self.assertIsNot(old, new)

    async def test_check_reports_auth_loss(self):
        await self.mgr.connect(self.ctx_a, self.ca.id)
        self.assertTrue(await self.mgr.check(self.ctx_a, self.ca.id))

        async def bad():
            raise ClientAuthError()
        self.mgr._clients[self.ca.id][1].whoami = bad
        self.assertFalse(await self.mgr.check(self.ctx_a, self.ca.id))
        self.assertEqual(self.ctx_a.scope.get_connection(self.ca.id).status, "auth_failed")

    async def test_shutdown_closes_everything(self):
        ca = await self.mgr.connect(self.ctx_a, self.ca.id)
        cb = await self.mgr.connect(self.ctx_b, self.cb.id)
        await self.mgr.shutdown()
        self.assertTrue(ca.closed and cb.closed)

    async def test_tampered_reference_cannot_expose_foreign_secret(self):
        """Даже если в БД подменить ссылку B на секрет A, токен A B не достанется."""
        self.repoint(self.cb.id, self.ref_a)
        with self.assertRaises(SecretOwnershipError):
            await self.mgr.connect(self.ctx_b, self.cb.id)
        self.assertNotIn("tokA", self.factory.calls)
        self.assertEqual(self.ctx_b.scope.get_connection(self.cb.id).status, "error")
        self.assertEqual(self.secrets.get(self.ref_a, self.ctx_a.user_id), "tokA")   # секрет A цел
        await self.mgr.disconnect(self.ctx_b, self.cb.id)                            # и не удаляется чужим
        self.assertEqual(self.secrets.get(self.ref_a, self.ctx_a.user_id), "tokA")
        self.assertEqual(self.ctx_b.scope.get_connection(self.cb.id).status, "disabled")

    async def test_add_connection_never_stores_plaintext(self):
        conn = sqlite3.connect(self.db.path)
        dump = "\n".join(conn.iterdump())
        conn.close()
        self.assertNotIn("tokA", dump)
        self.assertNotIn("tokB", dump)
        for f in (Path(self.tmp.name) / "secrets").glob("*.secret"):
            self.assertNotIn(b"tokA", f.read_bytes())
            self.assertNotIn(b"tokB", f.read_bytes())

    async def test_add_connection_limit_leaves_no_orphan_secret(self):
        files_before = sorted((Path(self.tmp.name) / "secrets").glob("*.secret"))
        from database.repository import ConnectionLimitError
        import dataclasses
        self.mgr.config = dataclasses.replace(self.config, connection_limits=(("START", 1), ("PRO", 1), ("ULTRA", 1)))
        with self.assertRaises(ConnectionLimitError):
            await self.mgr.add_connection_async(self.ctx_a, "second-token")
        self.assertEqual(sorted((Path(self.tmp.name) / "secrets").glob("*.secret")), files_before)
        with self.assertRaises(ValueError):
            await self.mgr.add_connection_async(self.ctx_b, "   ")

    async def test_logs_contain_no_secrets(self):
        self.factory.script["tokA"] = [ClientAuthError("tokA секрет")]
        with self.assertRaises(ClientAuthError):
            await self.mgr.connect(self.ctx_a, self.ca.id)
        text = " ".join(l["details"] + l["operation"] for l in self.ctx_a.scope.list_logs())
        self.assertNotIn("tokA", text)


if __name__ == "__main__":
    unittest.main()
