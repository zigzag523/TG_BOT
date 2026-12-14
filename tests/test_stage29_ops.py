from __future__ import annotations

import asyncio
import logging
from datetime import timedelta

from core.backup import make_backup
from core.logsafe import RedactFilter, redact
from core.permissions import Feature
from core.ratelimit import RateLimiter
from database.repository import iso
from modules.automation import AutomationRunner
from tests.base import A, Base
from tests.test_stage26_features import FakeRelist


class RateLimiterTests(Base):
    def test_window_blocks_then_recovers_and_isolates_users(self):
        t = [0.0]
        rl = RateLimiter(limit=3, window=10, clock=lambda: t[0])
        self.assertEqual([rl.allow(1) for _ in range(4)], [True, True, True, False])
        self.assertTrue(rl.allow(2))                       # другой пользователь не затронут
        t[0] = 10.0
        self.assertTrue(rl.allow(1))

    def test_key_capacity_is_hard_bounded_without_evicting_active_limits(self):
        t = [0.0]
        rl = RateLimiter(limit=1, window=10, clock=lambda: t[0], max_keys=2)
        self.assertTrue(rl.allow(1))
        self.assertTrue(rl.allow(2))
        self.assertFalse(rl.allow(3))                  # не вытесняем активный ключ
        self.assertFalse(rl.allow(1))                  # первый пользователь всё ещё ограничен
        t[0] = 10.0
        self.assertTrue(rl.allow(3))                   # истёкший старый ключ очищен
        self.assertLessEqual(len(rl._hits), 2)

    def test_invalid_key_capacity_is_rejected(self):
        with self.assertRaises(ValueError):
            RateLimiter(max_keys=0)


class RedactTests(Base):
    def test_secrets_removed(self):
        tg = "123456789:" + "A" * 35
        self.assertNotIn("A" * 35, redact(f"url bot{tg}/send"))
        self.assertNotIn("abc123secret", redact("login token=abc123secret ok"))
        self.assertNotIn("sometokenvalue12345", redact("Authorization: Bearer sometokenvalue12345"))
        self.assertEqual(redact("обычное сообщение"), "обычное сообщение")

    def test_json_and_quoted_credentials_are_redacted(self):
        raw = '{"api_key":"supplier key with spaces","password":"my pass phrase","token":"tok-123"}'
        clean = redact(raw)
        self.assertNotIn("supplier key with spaces", clean)
        self.assertNotIn("my pass phrase", clean)
        self.assertNotIn("tok-123", clean)
        self.assertIn('"api_key":"[скрыто]"', clean)

    def test_filter_suppresses_unformattable_records(self):
        record = logging.LogRecord("x", logging.INFO, "f", 1, "password=%s", ("hunter2", "extra"), None)
        RedactFilter().filter(record)
        self.assertEqual(record.getMessage(), "[log message suppressed: formatting failed]")
        self.assertIsNone(record.args)

    def test_filter_rewrites_record(self):
        rec = logging.LogRecord("x", logging.INFO, "f", 1, "password=%s", ("hunter2",), None)
        RedactFilter().filter(rec)
        self.assertNotIn("hunter2", rec.getMessage())


class BackupTests(Base):
    def test_backup_rotation_and_integrity(self):
        from datetime import datetime, timezone
        d = self.tmp.name + "/bk"
        for i in range(4):
            make_backup(self.db, d, keep=2, clock=lambda i=i: datetime(2026, 12, 1, 12, i, tzinfo=timezone.utc))
        import os
        files = sorted(os.listdir(d))
        self.assertEqual(len(files), 2)
        self.assertTrue(files[-1].endswith("T120300Z.db"))
        import os
        if os.name != "nt":
            self.assertEqual(os.stat(d).st_mode & 0o777, 0o700)
            self.assertEqual(os.stat(d + "/" + files[-1]).st_mode & 0o777, 0o600)
        self.assertFalse(any(name.endswith(".tmp") for name in os.listdir(d)))

    def test_backup_falls_back_when_android_storage_disallows_hardlinks(self):
        import errno
        from datetime import datetime, timezone
        from unittest.mock import patch

        d = self.tmp.name + "/shared"
        stamp = datetime(2026, 12, 1, 12, 30, tzinfo=timezone.utc)
        with patch("core.backup.os.link", side_effect=OSError(errno.EPERM, "hardlinks disabled")):
            path = make_backup(self.db, d, clock=lambda: stamp)
        self.assertTrue(path.is_file())
        self.assertEqual(self.db.integrity_problems(), [])
        self.assertFalse(any(name.endswith(".tmp") or name.endswith(".lock") for name in __import__("os").listdir(d)))


class AutomationFailureNoticeTests(Base):
    def setUp(self):
        Base.setUp(self)
        from database.models import Plan
        self.give(A, Plan.ULTRA)
        self.connect_test_account(A, "stage29-account")

    def test_user_notified_on_exception_not_on_success(self):
        async def scenario():
            ctx = self.perms.authorize(A, Feature.AUTOMATION_REPEAT)
            sent: list[tuple[int, str]] = []

            async def notify(tid, text):
                sent.append((tid, text))

            relist = FakeRelist(self.repo)
            runner = AutomationRunner(relist, notify=notify)
            task = await runner.create_relist_task(ctx, 15, 3)

            def make_due():
                s = dict(ctx.scope.get_task(task.id).settings)
                s["next_run_at"] = iso(self.now - timedelta(seconds=1))
                ctx.scope.update_task_settings(task.id, s)

            make_due()
            await runner.run_due(ctx, object())
            self.assertEqual(sent, [])                     # успех — тишина

            async def boom(*a, **k):
                raise RuntimeError("x")
            relist.run = boom
            make_due()
            await runner.run_due(ctx, object())
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0][0], A)
        asyncio.run(scenario())
