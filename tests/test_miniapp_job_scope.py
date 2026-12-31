"""Synthetic HTTP and durable job identity regressions (#29)."""
import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

from bot.miniapp.server import JOBS_KEY, MiniAppJobManager, MiniAppJobConflictError, create_app
from config import Config
from database.jobs import MiniAppJobStore
from database.models import Plan
from tests.base import A, B, OWNER, Base
from tests.test_miniapp_server import TOKEN, signed_init_data


class ScopedJobTests(Base):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.ULTRA, 30)
        self.store1 = self.connect_test_account(A, "job-one")
        self.store2 = self.connect_test_account(A, "job-two")
        self.uid = self.scope(A).user_id
        self.scope(A).set_active_connection(self.store1)
        self.store = MiniAppJobStore(self.db, clock=lambda: self.now)
        self.config = Config(db_path=self.db.path, owner_telegram_id=OWNER, license_pepper="p" * 32,
                             telegram_bot_token=TOKEN, mini_app_auth_max_age_seconds=3600)
        self.calls = []

    def client(self):
        async def report(tid, deal_id, description, problem_id, request_id):
            self.calls.append((tid, deal_id, description, self.perms.authorize_basic(tid).scope.connection_id))
            return {"message": "synthetic-result"}
        async def operations(_tid):
            return {}
        service = SimpleNamespace(repo=self.repo, perms=self.perms, miniapp_report_deal_problem=report,
                                  miniapp_operations=operations)
        return TestClient(TestServer(create_app(self.config, service)))

    def headers(self, client, tid=A):
        return {"Authorization": "tma " + signed_init_data(tid), "Origin": str(client.make_url("/").origin())}

    async def post(self, client, deal="deal-a", text="A sufficiently long fixture", tid=A, key="request-fixture-1234"):
        return await client.post(f"/api/deals/{deal}/problem", headers=self.headers(client, tid),
                                 json={"description": text, "problem_type_id": "type",
                                       "request_id": key})

    async def result(self, client, job_id, tid=A):
        return await client.get(f"/api/jobs/{job_id}", headers=self.headers(client, tid))

    async def wait_result(self, client, jid, tid=A):
        for _ in range(50):
            response = await self.result(client, jid, tid)
            if response.status != 200:
                return response.status, await response.json()
            body = await response.json()
            if body["status"] != "running":
                return response.status, body
            await asyncio.sleep(.01)
        raise AssertionError("job didn't finish")

    def test_same_payload_reuses_but_changed_body_or_resource_returns_conflict(self):
        async def scenario():
            client = self.client()
            await client.start_server()
            try:
                first = await self.post(client)
                self.assertEqual(first.status, 202)
                jid = (await first.json())["job_id"]
                self.assertEqual((await self.wait_result(client, jid))[1]["status"], "succeeded")
                retry = await self.post(client)
                self.assertEqual((await retry.json())["job_id"], jid)
                for changed in (await self.post(client, text="Another valid description"),
                                await self.post(client, deal="deal-b")):
                    self.assertEqual(changed.status, 409, await changed.text())
                    self.assertEqual((await changed.json())["error"], "job_request_conflict")
                self.assertEqual(len(self.calls), 1)
                row = self.store.get(A, jid)
                self.assertEqual((row["user_id"], row["connection_id"], row["required_features"]),
                                 (self.uid, self.store1, "reconcile"))
                self.assertEqual(len(row["request_hash"]), 64)
                self.assertNotIn("sufficiently long", row["request_hash"])
                # Current selection is part of the scope. Same key in another
                # explicitly selected store creates its own job, not a reuse.
                self.scope(A).set_active_connection(self.store2)
                self.assertEqual((await self.result(client, jid)).status, 404)
                next_job = await self.post(client)
                jid2 = (await next_job.json())["job_id"]
                self.assertNotEqual(jid, jid2)
                self.assertEqual((await self.wait_result(client, jid2))[1]["status"], "succeeded")
                self.assertEqual(self.calls[-1][-1], self.store2)
                self.scope(A).set_active_connection(self.store1)
                self.assertEqual((await self.result(client, jid)).status, 200)
                self.assertEqual((await self.result(client, jid2)).status, 404)
            finally:
                await client.close()
        asyncio.run(scenario())

    def test_durable_matching_retry_and_conflict_after_restart(self):
        async def scenario():
            first = self.client()
            await first.start_server()
            try:
                jid = (await (await self.post(first)).json())["job_id"]
                self.assertEqual((await self.wait_result(first, jid))[1]["status"], "succeeded")
            finally:
                await first.close()
            second = self.client()
            await second.start_server()
            try:
                retry = await self.post(second)
                self.assertEqual((await retry.json())["job_id"], jid)
                changed = await self.post(second, deal="another-deal")
                self.assertEqual(changed.status, 409)
                self.assertEqual(len(self.calls), 1)
            finally:
                await second.close()
        asyncio.run(scenario())

    def test_legacy_unverified_job_blocks_replay_and_result(self):
        self.store.create("legacy", A, "deal_problem_report", idempotency_key="request-fixture-1234")
        self.store.finish("legacy", "succeeded", {"message": "legacy-result"})
        async def scenario():
            client = self.client()
            await client.start_server()
            try:
                self.assertEqual((await self.result(client, "legacy")).status, 404)
                self.assertEqual((await self.post(client)).status, 409)
                self.assertEqual(self.calls, [])
            finally:
                await client.close()
        asyncio.run(scenario())

    def test_new_job_result_and_recent_denied_after_member_revocation(self):
        row = self.scope(A).team_member_add(B, "operator")
        self.accept_team_invite(B, self.uid)
        async def scenario():
            client = self.client()
            await client.start_server()
            try:
                started = await self.post(client, tid=B)
                self.assertEqual(started.status, 202, await started.text())
                jid = (await started.json())["job_id"]
                self.assertEqual((await self.wait_result(client, jid, B))[1]["status"], "succeeded")
                self.assertEqual(self.store.get(B, jid)["user_id"], self.uid)
                self.scope(A).team_member_remove(row["id"])
                self.assertEqual((await self.result(client, jid, B)).status, 404)
                recent = await client.get("/api/operations", headers=self.headers(client, B))
                self.assertEqual((await recent.json())["jobs"], [])
                self.assertEqual((await self.post(client, tid=B)).status, 403)
                self.assertEqual(len(self.calls), 1)
            finally:
                await client.close()
        asyncio.run(scenario())

    def test_new_persisted_job_denied_after_subscription_expiry(self):
        async def scenario():
            client = self.client()
            await client.start_server()
            try:
                jid = (await (await self.post(client)).json())["job_id"]
                self.assertEqual((await self.wait_result(client, jid))[1]["status"], "succeeded")
                self.now += timedelta(days=31)
                response = await self.result(client, jid)
                self.assertEqual(response.status, 404)
                self.assertNotIn("synthetic-result", await response.text())
                self.assertEqual((await self.post(client)).status, 403)
                self.assertEqual(len(self.calls), 1)
            finally:
                await client.close()
        asyncio.run(scenario())

    def test_connection_switch_between_enqueue_and_runner_entry_denies_execution(self):
        async def scenario():
            client = self.client()
            await client.start_server()
            try:
                manager = client.server.app[JOBS_KEY]
                original = manager._execute
                async def switch_before_execute(job_id, runner, timeout=None):
                    self.scope(A).set_active_connection(self.store2)
                    await original(job_id, runner, timeout)
                with patch.object(manager, "_execute", new=switch_before_execute):
                    started = await self.post(client)
                    self.assertEqual(started.status, 202)
                    jid = (await started.json())["job_id"]
                    for _ in range(50):
                        if self.store.get(A, jid)["status"] != "running":
                            break
                        await asyncio.sleep(.01)
                    self.assertEqual(self.store.get(A, jid)["status"], "failed")
                    self.assertEqual(self.calls, [])
                    self.assertEqual((await self.result(client, jid)).status, 404)
            finally:
                await client.close()
        asyncio.run(scenario())

    def test_no_entitlement_no_job_created(self):
        self.repo.set_current_plan(self.uid, Plan.START)
        async def scenario():
            client = self.client()
            await client.start_server()
            try:
                denied = await self.post(client)
                self.assertEqual(denied.status, 403)
                self.assertEqual(self.store.recent(A), [])
                self.assertEqual(self.calls, [])
            finally:
                await client.close()
        asyncio.run(scenario())

    def test_keyed_manager_requires_explicit_request_fingerprint(self):
        manager = MiniAppJobManager(store=self.store)
        with self.assertRaises(MiniAppJobConflictError):
            manager.start(A, "deal_problem_report", lambda: asyncio.sleep(0), idempotency_key="no-hash")
        self.assertEqual(self.store.count_running(), 0)
