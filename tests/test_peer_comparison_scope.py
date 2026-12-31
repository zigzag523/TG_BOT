"""Owner-only new peer metadata; legacy competitor response is unchanged."""
import asyncio
from unittest.mock import patch

from bot.service import BotService
from database.models import Plan
from tests.base import A, B, Base


class TestPeerComparisonScope(Base):
    def setUp(self):
        super().setUp()
        self.give(A,Plan.ULTRA)
        self.give(B,Plan.ULTRA)
        self.shop=self.connect_test_account(A,"seller-one")
        self.scope_=self.scope(A).bind(self.shop)
        self.scope_.competitor_watch_add("peer","observed",100)
        self.svc=object.__new__(BotService)
        self.svc.repo=self.repo;self.svc.perms=self.perms

    def read(self,actor=A):
        return asyncio.run(self.svc.miniapp_competitors(actor))

    def assert_unavailable(self,result):
        self.assertIsNone(result["comparison_connection_id"])
        self.assertIsNone(result["comparison_as_of"])

    def test_unique_explicit_or_stale_selector(self):
        self.assertEqual(self.read()["comparison_connection_id"],self.shop)
        two=self.connect_test_account(A,"seller-two")
        self.scope_.update_settings({"active_connection_id":None})
        result=self.read()
        self.assert_unavailable(result);self.assertEqual(len(result["items"]),1)
        self.scope_.update_settings({"active_connection_id":99999})
        self.assert_unavailable(self.read())
        self.scope_.update_settings({"active_connection_id":True})
        self.assert_unavailable(self.read())
        self.scope_.set_active_connection(self.shop)
        self.assertEqual(self.read()["comparison_connection_id"],self.shop)
        self.scope_.set_active_connection(two)
        self.assertEqual(self.read()["comparison_connection_id"],two)
        self.assertEqual(self.read()["items"],[])

    def test_invalid_identity_nonactive_and_no_secret_projection(self):
        row=self.scope_.get_connection(self.shop)
        self.assertNotIn(row.credentials_ref,str(self.read()))
        for account,ref,status in ((" seller-one ",row.credentials_ref,"active"),(" ",row.credentials_ref,"active"),
                                   ("seller-one"," ","active"),("seller-one",row.credentials_ref,"auth_failed"),
                                   ("seller-one",row.credentials_ref,"disabled")):
            with self.subTest(account=account,status=status):
                with self.db.tx() as c:
                    c.execute("UPDATE playerok_connections SET playerok_account_id=?,encrypted_credentials_reference=?,connection_status=? WHERE id=?",
                              (account,ref,status,self.shop))
                self.assert_unavailable(self.read())
        self.assert_unavailable(self.read(B))

    def test_rekey_and_revocation_during_read_null_metadata_only(self):
        cls=type(self.scope_);original=cls.competitor_recent_points
        def rotate(scope,watch_ids):
            result=original(scope,watch_ids)
            row=scope.get_connection(self.shop)
            scope.replace_connection_credentials_ref(self.shop,row.credentials_ref,"new-opaque-ref",verified_id=row.playerok_account_id)
            return result
        with patch.object(cls,"competitor_recent_points",rotate):
            result=self.read();self.assert_unavailable(result);self.assertEqual(len(result["items"]),1)
        self.assertEqual(self.read()["comparison_connection_id"],self.shop)

        def expire(scope,watch_ids):
            result=original(scope,watch_ids)
            from datetime import timedelta
            self.now+=timedelta(days=31)
            return result
        with patch.object(cls,"competitor_recent_points",expire):
            self.assert_unavailable(self.read())

    def test_after_read_selected_change_null_metadata(self):
        two=self.connect_test_account(A,"seller-two")
        self.scope_.set_active_connection(self.shop)
        cls=type(self.scope_);original=cls.competitor_recent_points
        def switch(scope,watch_ids):
            result=original(scope,watch_ids)
            scope.set_active_connection(two)
            return result
        with patch.object(cls,"competitor_recent_points",switch):
            self.assert_unavailable(self.read())
