"""Synthetic restoration with fake transport: no real order or real credentials."""
import asyncio
from pathlib import Path
import sqlite3
from unittest.mock import AsyncMock, patch

from core.backup import make_backup, restore_backup, rollback_restore
from core.restore_quarantine import RestoreQuarantined, assert_unquarantined, marker_path
from core.stock_identity import StockLot
from database.engine import Database
from plugins.order_journal import OrderJournal
from tests.test_stock_history import StockFixture


class RestoreQuarantine(StockFixture):
    def snapshot(self):
        return make_backup(self.db, Path(self.tmp.name) / 'backup', clock=lambda: self.now)

    def test_restore_pre_send_never_reissues_code_or_allows_procurement_claim(self):
        asyncio.run(self.delivery.add_stock(self.ctx, '*', ['synthetic-old', 'synthetic-new'],
                                            require_selected=True, lot=StockLot(3001)))
        backup = self.snapshot()
        client = AsyncMock()
        self.cache_delivery_client(self.delivery.manager, self.ctx, client)
        def send(deal_id):
            deal = dict(id=deal_id, item_id='item', item_name='Fixture', direction='OUT', status='PAID', chat_id='chat-' + deal_id)
            client.get_deal.return_value = deal
            return asyncio.run(self.delivery.handle(self.ctx, client, deal))
        self.assertEqual(send('first'), 'sent')
        self.assertEqual(client.send_message.await_count, 1)
        result = restore_backup(self.db.path, backup, lock_root=Path(self.tmp.name))
        self.assertTrue(Path(result['quarantine']).is_file())
        self.assertEqual(self.db.integrity_problems(), [])
        with self.assertRaises(RestoreQuarantined):
            send('second')
        self.assertEqual(client.send_message.await_count, 1)
        with self.assertRaises(RestoreQuarantined):
            Database(self.db.path).migrate()
        journal = OrderJournal(self.db.path, tenant_id='tenant', seller_id='seller', connection_id='shop', provider='yupay')
        with self.assertRaises(RestoreQuarantined):
            journal.claim('synthetic', 'a'*64, '1.00')
        # The embedded marker survives moving/backing up a restored database.
        copied = self.db.backup(Path(self.tmp.name) / 'moved.db')
        self.assertFalse(marker_path(copied).exists())
        with self.assertRaises(RestoreQuarantined):
            assert_unquarantined(copied)
        with self.assertRaises(RestoreQuarantined), Database(copied).tx():
            self.fail('write must not begin')
        with self.assertRaises(sqlite3.OperationalError), Database(copied).tx(write=False) as c:
            c.execute("CREATE TABLE unexpected(x)")
        with self.assertRaises(RestoreQuarantined):
            restore_backup(self.db.path, backup, force=True)
        rollback_restore(self.db.path, lock_root=Path(self.tmp.name))
        assert_unquarantined(self.db.path)
        # The pre-restore record is back; the new PAID receives the unused unit.
        self.assertEqual(send('second'), 'sent')
        self.assertEqual([x.args[1] for x in client.send_message.await_args_list], ['synthetic-old','synthetic-new'])

    def test_interrupted_replace_leaves_external_fence_on_original_db(self):
        backup = self.snapshot()
        with patch('core.backup.os.replace', side_effect=OSError('synthetic interruption')):
            with self.assertRaises(OSError):
                restore_backup(self.db.path, backup, lock_root=Path(self.tmp.name))
        self.assertTrue(marker_path(self.db.path).exists())
        with self.assertRaises(RestoreQuarantined):
            assert_unquarantined(self.db.path)
        with self.db.tx(write=False) as c:
            self.assertIsNone(c.execute("SELECT 1 FROM sqlite_master WHERE name='restore_quarantine'").fetchone())
        with self.assertRaises(RestoreQuarantined), self.db.tx():
            self.fail('write must not begin')

    def test_rollback_refuses_changed_safety_copy(self):
        backup = self.snapshot()
        result = restore_backup(self.db.path, backup, lock_root=Path(self.tmp.name))
        with Path(result['safety_copy']).open('ab') as stream:
            stream.write(b'changed')
        with self.assertRaises(RestoreQuarantined):
            rollback_restore(self.db.path, lock_root=Path(self.tmp.name))
        self.assertTrue(marker_path(self.db.path).exists())
