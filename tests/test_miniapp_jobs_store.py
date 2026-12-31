"""Устойчивые фоновые задания Mini App (P1-01).

Проверяются сценарии, которые нельзя проверить только памятью процесса:
рестарт, повтор запроса, два одновременных подтверждения, истёкший lease,
переключение аккаунта, блокировка пользователя и отмена задания.
"""
from __future__ import annotations

import asyncio
import hashlib
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from database.jobs import MiniAppJobStore
from database.engine import Database
from bot.miniapp.server import MiniAppJobLimitError, MiniAppJobManager
from tests.base import A, B, Base


class MiniAppJobStoreTests(Base):
    def setUp(self):
        super().setUp()
        self.store = MiniAppJobStore(self.db, clock=lambda: self.now)

    def test_job_survives_restart_and_is_marked_interrupted(self):
        self.assertTrue(self.store.create("job-1", A, "relist"))
        self.assertEqual(self.store.count_running(), 1)
        # «Рестарт процесса»: новое хранилище на той же БД.
        restarted = MiniAppJobStore(self.db)
        self.assertEqual(restarted.interrupt_running(), 1)
        job = restarted.get(A, "job-1")
        self.assertEqual(job["status"], "interrupted")
        self.assertEqual(job["error_code"], "process_restart")
        self.assertEqual(job["result"]["error"], "job_interrupted")
        self.assertIn("Проверьте состояние", job["result"]["message"])
        self.assertEqual(restarted.interrupt_running(), 0)   # идемпотентно

    def test_idempotency_key_is_unique_per_user_and_action(self):
        self.assertTrue(self.store.create("job-a", A, "confirm", idempotency_key="key-1"))
        self.assertFalse(self.store.create("job-b", A, "confirm", idempotency_key="key-1"))
        self.assertTrue(self.store.create("job-c", B, "confirm", idempotency_key="key-1"))
        self.assertTrue(self.store.create("job-d", A, "relist", idempotency_key="key-1"))
        found = self.store.find_by_idempotency(A, "confirm", "key-1")
        self.assertEqual(found["job_id"], "job-a")
        self.assertIsNone(self.store.find_by_idempotency(A, "confirm", ""))

    def test_jobs_are_isolated_between_telegram_users(self):
        self.store.create("job-a", A, "relist")
        self.assertIsNone(self.store.get(B, "job-a"))
        self.assertEqual(self.store.recent(B), [])
        self.assertEqual([row["job_id"] for row in self.store.recent(A)], ["job-a"])
        self.assertEqual(self.store.count_running(A), 1)
        self.assertEqual(self.store.count_running(B), 0)

    def test_finish_is_terminal_and_stores_safe_result(self):
        self.store.create("job-1", A, "relist")
        self.assertTrue(self.store.finish("job-1", "failed",
                                          {"message": "Проверьте статус", "error": "client_forbidden"},
                                          error_code="client_forbidden"))
        job = self.store.get(A, "job-1")
        self.assertEqual(job["status"], "failed")
        self.assertEqual(job["error_code"], "client_forbidden")
        self.assertEqual(job["result"]["error"], "client_forbidden")
        self.assertEqual(job["progress"], 100)
        self.assertIsNone(job["lease_until"])
        self.assertEqual(self.store.count_running(), 0)
        with self.assertRaises(ValueError):
            self.store.finish("job-1", "running")

    def test_prune_keeps_active_jobs_and_recent_history(self):
        self.store.create("active", A, "relist")
        self.store.create("done", A, "relist")
        self.store.finish("done", "succeeded", {"message": "ok"})
        self.now += timedelta(seconds=7200)
        self.assertEqual(self.store.prune(keep_seconds=3600), 1)
        self.assertIsNotNone(self.store.get(A, "active"))
        self.assertIsNone(self.store.get(A, "done"))

    def test_account_switch_does_not_change_job_owner(self):
        connection = self.connect_test_account(A, "account-1")
        self.store.create("job-1", A, "relist", connection_id=connection)
        other = self.connect_test_account(A, "account-2")
        job = self.store.get(A, "job-1")
        self.assertEqual(job["connection_id"], connection)
        self.assertNotEqual(job["connection_id"], other)
        self.store.create("job-2", A, "relist", connection_id=other)
        self.assertEqual(self.store.count_running(A), 2)

    def test_expired_lease_is_not_considered_running(self):
        self.store.create("job-lease", A, "relist")
        self.assertEqual(self.store.find_running(A, "relist")["job_id"], "job-lease")
        self.assertTrue(self.store.held_lease("job-lease", A))
        self.now += timedelta(seconds=901)
        self.assertIsNone(self.store.find_running(A, "relist"))
        self.assertFalse(self.store.held_lease("job-lease", A))

    def test_large_result_is_truncated_to_valid_json(self):
        self.store.create("job-big", A, "relist")
        payload = {"message": "x" * 50_000, "items": [{"id": i} for i in range(5000)], "success": True}
        self.assertTrue(self.store.finish("job-big", "succeeded", payload))
        job = self.store.get(A, "job-big")
        self.assertIsInstance(job["result"], dict)
        self.assertTrue(job["result"].get("truncated"))
        self.assertEqual(job["status"], "succeeded")

    def test_different_idempotency_keys_are_not_merged(self):
        manager = MiniAppJobManager(store=self.store)

        async def scenario():
            release = asyncio.Event()

            async def runner():
                await release.wait()
                return {"message": "ok"}

            first = manager.start(A, "promotion_purchase", runner, idempotency_key="req-A", request_hash=hashlib.sha256(b"req-A").hexdigest())
            second = manager.start(A, "promotion_purchase", runner, idempotency_key="req-B", request_hash=hashlib.sha256(b"req-B").hexdigest())
            release.set()
            await asyncio.sleep(0.02)
            await manager.close()
            return first, second

        first, second = asyncio.run(scenario())
        self.assertNotEqual(first["job_id"], second["job_id"])
        self.assertTrue(first["reused"] is False and second["reused"] is False)


class MiniAppJobManagerPersistenceTests(Base):
    def setUp(self):
        super().setUp()
        self.store = MiniAppJobStore(self.db, clock=lambda: self.now)
        self.manager = MiniAppJobManager(store=self.store)

    def tearDown(self):
        asyncio.run(self.manager.close())

    def run_job(self, coro_factory):
        async def scenario():
            started = self.manager.start(A, "relist", coro_factory)
            for _ in range(50):
                await asyncio.sleep(0.01)
                job = self.manager.get(A, started["job_id"])
                if job and job["status"] != "running":
                    return job
            raise AssertionError("задание не завершилось")

        return asyncio.run(scenario())

    def test_successful_job_is_persisted_for_later_inspection(self):
        async def runner():
            return {"message": "Готово", "changed": True}

        job = self.run_job(runner)
        self.assertEqual(job["status"], "succeeded")
        stored = self.store.get(A, job["job_id"])
        self.assertEqual(stored["status"], "succeeded")
        self.assertEqual(stored["result"]["message"], "Готово")
        self.assertEqual(self.store.recent(A)[0]["job_id"], job["job_id"])

    def test_failed_job_stores_error_code_without_internal_message(self):
        async def runner():
            raise RuntimeError("секретный текст исключения")

        job = self.run_job(runner)
        self.assertEqual(job["status"], "failed")
        stored = self.store.get(A, job["job_id"])
        self.assertEqual(stored["error_code"], "RuntimeError")
        self.assertNotIn("секретный текст", stored["result"]["message"])

    def test_duplicate_confirmation_returns_same_job_after_restart(self):
        async def slow():
            await asyncio.sleep(0.2)
            return {"message": "Готово"}

        async def scenario():
            first = self.manager.start(A, "relist", slow, idempotency_key="token-1", request_hash=hashlib.sha256(b"token-1").hexdigest())
            second = self.manager.start(A, "relist", slow, idempotency_key="token-1", request_hash=hashlib.sha256(b"token-1").hexdigest())
            self.assertEqual(first["job_id"], second["job_id"])
            self.assertTrue(second["reused"])
            await asyncio.sleep(0.3)
            return first["job_id"]

        job_id = asyncio.run(scenario())
        # Новый процесс (пустая память) видит задание в SQLite.
        restarted = MiniAppJobManager(store=MiniAppJobStore(self.db, clock=lambda: self.now))
        try:
            job = restarted.get(A, job_id)
            self.assertIsNotNone(job)
            self.assertEqual(job["status"], "succeeded")
            self.assertIsNone(restarted.get(B, job_id))     # чужое задание недоступно
        finally:
            asyncio.run(restarted.close())

    def test_repeat_after_crash_is_not_started_automatically(self):
        self.store.create("crashed", A, "relist", idempotency_key="token-9",
                          request_hash=hashlib.sha256(b"token-9").hexdigest())
        self.store.interrupt_running()
        restarted = MiniAppJobManager(store=self.store)
        try:
            result = restarted.start(A, "relist", lambda: asyncio.sleep(0), idempotency_key="token-9", request_hash=hashlib.sha256(b"token-9").hexdigest())
            self.assertTrue(result["reused"])
            self.assertEqual(result["job_id"], "crashed")
            self.assertEqual(result["status"], "interrupted")
            self.assertEqual(self.store.count_running(), 0)
        finally:
            asyncio.run(restarted.close())

    def test_active_job_limit_counts_persisted_jobs(self):
        for index in range(self.manager.max_active_per_user):
            self.store.create(f"job-{index}", A, f"action-{index}")
        with self.assertRaises(MiniAppJobLimitError):
            self.manager.start(A, "new-action", lambda: asyncio.sleep(0))
        # Чужой пользователь не упирается в лимит этого.
        async def quick():
            return {"message": "ok"}

        async def scenario():
            started = self.manager.start(B, "new-action", quick)
            await asyncio.sleep(0.05)
            return started

        self.assertEqual(asyncio.run(scenario())["status"], "running")

    def test_blocked_user_jobs_are_still_scoped_and_readable_only_by_owner(self):
        user = self.repo.find_user_by_telegram_id(A)
        self.store.create("job-blocked", A, "relist")
        self.users.set_blocked(self.repo.find_user_by_telegram_id(1).id, user.id, True)
        self.assertIsNotNone(self.store.get(A, "job-blocked"))
        self.assertIsNone(self.store.get(B, "job-blocked"))


if __name__ == "__main__":
    unittest.main()
