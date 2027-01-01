"""Offline documented selected ReSellCodes catalogue contract tests."""
import asyncio
from unittest.mock import Mock
from core.permissions import AccessDenied,Feature
from database.models import Plan
from modules.plugin_manager import PluginError
from modules.resellcodes_giftcard_catalogue import browse_resellcodes_giftcards
from tests.base import A,B,Base

KEY="rsc_live_"+"a"*48


class RSCGiftcards(Base):
    def setUp(self):
        super().setUp()
        self.give(A,Plan.ULTRA);self.give(B,Plan.ULTRA)
        self.cid=self.connect_test_account(A,"seller-a")
        self.other=self.connect_test_account(B,"seller-b")
        self.ctx=self.perms.authorize(A,Feature.PLUGINS)
        self.ctx.scope.save_plugin_connection("resellcodes_rest","a"*32)
        self.secrets=Mock();self.secrets.get.return_value=KEY
        self.calls=[]
        self.categories=[dict(category_id="steam_us",name="Steam US")]
        self.variants=[dict(card_id="steam_10",name="Steam card",price_usd="9.5000",stock=10,min_quantity=1,max_quantity=9)]
        self.rotate=False

    def factory(self,key):
        self.assertEqual(key,KEY)
        return self

    async def _get(self,path,params=None,before_send=None):
        if before_send is not None:before_send()
        self.calls.append((path,params))
        if self.rotate:self.ctx.scope.save_plugin_connection("resellcodes_rest","b"*32)
        if path=="/gift-cards/categories":return dict(object="list",total=len(self.categories),data=self.categories)
        self.assertEqual(path,"/gift-cards/categories/steam_us/cards")
        return dict(object="gift_card_offers",category_id="steam_us",name="Steam US",offers=self.variants)

    def read(self,**kwargs):
        args=dict(shop=str(self.cid),reauthorize=lambda:self.perms.authorize(A,Feature.PLUGINS,audit=False),
                  client_factory=self.factory,clock=self.repo.clock)
        return asyncio.run(browse_resellcodes_giftcards(self.ctx,self.secrets,**(args|kwargs)))

    def test_selected_only_and_exact_money(self):
        data=self.read(search="Steam")
        self.assertEqual(self.calls,[("/gift-cards/categories",dict(limit=600,q="Steam"))])
        self.assertIsNone(data["detail"])
        data=self.read(product_id="steam_us")
        self.assertEqual(self.calls[-1],("/gift-cards/categories/steam_us/cards",None))
        row,=data["detail"]["variants"]
        self.assertEqual((row["variant_id"],row["supplier_price_usd"],row["stock"],row["min_quantity"],row["max_quantity"]),
                         ("steam_10","9.5000",10,1,9))
        self.assertIsNone(row["face_amount"]);self.assertIsNone(row["region"]);self.assertFalse(row["can_submit"])
        self.assertNotIn(KEY,str(data))

    def test_scope_rotation_and_unknown_category(self):
        with self.assertRaises(AccessDenied):self.read(shop=str(self.other))
        self.secrets.get.assert_not_called();self.assertEqual(self.calls,[])
        with self.assertRaises(PluginError):self.read(product_id="absent")
        self.assertEqual(len(self.calls),1)
        self.rotate=True
        with self.assertRaises(AccessDenied):self.read(product_id="steam_us")
        self.assertEqual(len(self.calls),2)

    def test_duplicate_invalid_price_and_quantity(self):
        self.variants.extend([dict(self.variants[0]),dict(card_id="another",name="Unknown",price_usd=3,stock=-1,min_quantity=5,max_quantity=1)])
        data=self.read(product_id="steam_us")
        row,=data["detail"]["variants"]
        self.assertEqual(row["variant_id"],"another")
        self.assertIsNone(row["supplier_price_usd"]);self.assertIsNone(row["stock"]);self.assertIsNone(row["min_quantity"])
        self.assertTrue(data["detail"]["partial"])

    def test_local_page_no_cursor(self):
        self.categories=[dict(category_id=f"c{i}",name=f"Card {i}") for i in range(40)]
        data=self.read(page=2)
        self.assertEqual(data["products"][0]["product_id"],"c20")
        self.assertEqual(self.calls,[("/gift-cards/categories",dict(limit=600))])
