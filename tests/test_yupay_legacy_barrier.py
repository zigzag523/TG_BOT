"""Migration acceptance against genuine pre-barrier checkout rows; no live I/O."""
from pathlib import Path
import shutil
import sqlite3
from tempfile import TemporaryDirectory
from unittest.mock import patch

from database import engine
from tests.base import A, B
from tests.test_yupay_live_contract import CODE
from tests import test_yupay_manual_purchase as manual


def test_legacy_voucher_is_manual_only_after_real_upgrade():
    # The genuine setup, payment settlement and encrypted code path are reused.
    # Keep both disposition/barrier migrations absent. Current Merchant funding
    # correctly requires the later additive paid journal schema; install its
    # dependencies without applying 081/083, then exercise that migration on
    # the genuine pre-disposition voucher. No production fallback to old schema.
    case = manual.TestManual("test_actual_shape_manual_order_single_charge_replay_and_secure_code")
    with TemporaryDirectory() as folder:
        pre = Path(folder)
        for file in engine.MIGRATIONS_DIR.glob("*.sql"):
            if int(file.name[:3]) <= 80 or int(file.name[:3]) in (82,86,87):
                shutil.copyfile(file, pre / file.name)
        with patch.object(engine, "MIGRATIONS_DIR", pre):
            case.setUp()
        try:
            assert case.service.submit(A, case.oid, consent_digest=case.review()) == "UNKNOWN"
            assert case.service.reconcile(A, case.oid) == "SUCCESS"
            with case.db.tx(write=False) as c:
                assert not c.execute("SELECT 1 FROM sqlite_master WHERE name IN ('yupay_artifact_dispositions','yupay_legacy_artifact_barrier')").fetchone()
                row = c.execute("SELECT user_id,fingerprint,artifact_digest FROM yupay_live_manual_orders WHERE order_id=?", (case.oid,)).fetchone()
                assert row is not None
            calls = list(case.calls)
            applied = case.db.migrate()
            assert "081_yupay_artifact_disposition" in applied
            assert "083_yupay_legacy_artifact_barrier" in applied
            assert case.db.migrate() == []
            with case.db.tx(write=False) as c:
                assert c.execute("SELECT order_id FROM yupay_legacy_artifact_barrier").fetchone()[0] == case.oid
                assert c.execute("SELECT COUNT(*) FROM yupay_artifact_dispositions").fetchone()[0] == 0
            # Delivery claim is rejected even though all purchase/capture proofs match.
            with case.assertRaisesRegex(sqlite3.IntegrityError, "legacy voucher"), case.db.tx(durable=True) as c:
                c.execute("INSERT INTO yupay_artifact_dispositions(order_id,user_id,fingerprint,artifact_digest,kind,target_digest) VALUES(?,?,?,?,?,?)",
                          (case.oid, *tuple(row), "delivery_claim", "b" * 64))
            for sql in (
                "DELETE FROM yupay_legacy_artifact_barrier",
                "UPDATE yupay_legacy_artifact_barrier SET order_id=order_id",
                "INSERT OR REPLACE INTO yupay_legacy_artifact_barrier SELECT order_id FROM yupay_legacy_artifact_barrier",
            ):
                with case.assertRaisesRegex(sqlite3.IntegrityError, "immutable"), case.db.tx() as c:
                    c.execute(sql)
            assert case.service.retrieve_code(A, case.oid) == CODE
            assert case.service.retrieve_code(A, case.oid) == CODE
            with case.assertRaises(ValueError):
                case.service.retrieve_code(B, case.oid)
            assert case.calls == calls
            assert case.db.integrity_problems() == []
        finally:
            case.doCleanups()


def test_post_migration_artifact_does_not_enter_legacy_barrier():
    case = manual.TestManual("test_actual_shape_manual_order_single_charge_replay_and_secure_code")
    case.setUp()
    try:
        assert case.service.submit(A, case.oid, consent_digest=case.review()) == "UNKNOWN"
        assert case.service.reconcile(A, case.oid) == "SUCCESS"
        with case.db.tx(write=False) as c:
            assert c.execute("SELECT COUNT(*) FROM yupay_legacy_artifact_barrier").fetchone()[0] == 0
        # This does NOT imply delivery authorization: normal manual reveal still applies.
        assert case.service.retrieve_code(A, case.oid) == CODE
    finally:
        case.doCleanups()
