"""Official GTD documented envelopes; all provider requests use MockTransport."""
import asyncio
import json
from unittest.mock import Mock
import httpx
from core.permissions import Feature, AccessDenied
from database.models import Plan
from modules.gtd_giftcards import browse_gtd_giftcards
from modules.partner_catalogs import scoped_key, PartnerCatalogError
from tests.base import Base, A, B

PID="a"*24
VID="b"*24
KEY="fixture-opaque-gtd-key"


class GTDGiftCards(Base):
    def setUp(self):
        super().setUp()
        self.give(A,Plan.ULTRA)
        self.cid=self.connect_test_account(A,"seller-a")
        self.ctx=self.perms.authorize(A,Feature.PLUGINS)
        self.key=scoped_key(self.ctx.scope,"gtd")
        self.ctx.scope.save_plugin_connection(self.key,"a"*32)
        self.secrets=Mock()
        self.secrets.get.return_value=KEY
        self.calls=[]
        self.rotate=False
        self.product=dict(id=PID,type="giftcards",title="Example 10 USD card",region="US",
                          currency="USDT",from_price="10.5000",available=True,option_count=1)
        self.detail=dict(id=PID,type="giftcards",title=self.product["title"],region="US",variants=[
            dict(id=VID,title="Example 10 USD",region="US",currency="USDT",price="10.5000",available=True,
                 fields=[dict(key="email",type="email",required=True)])])

    def respond(self,request):
        self.assertEqual(request.method,"POST")
        self.assertEqual(request.headers["Authorization"],"Bearer "+KEY)
        path=request.url.path.rsplit("/",1)[1]
        body=json.loads(request.content)
        self.calls.append((path,body))
        if path=="catalogue":
            result=dict(products=[self.product],page=body["page"],per_page=20,total=21,total_pages=2)
        elif path=="product":
            result=self.detail
        else:self.fail("Forbidden quote/order endpoint")
        if self.rotate:self.ctx.scope.save_plugin_connection(self.key,"b"*32)
        return httpx.Response(200,json=dict(success=True,data=result))

    def browse(self,**changes):
        args=dict(shop=str(self.cid),reauthorize=lambda:self.perms.authorize(A,Feature.PLUGINS,audit=False),
                  client_factory=lambda **kw:httpx.AsyncClient(transport=httpx.MockTransport(self.respond),**kw),clock=self.repo.clock)
        return asyncio.run(browse_gtd_giftcards(self.ctx,self.secrets,**(args|changes)))

    def test_page_and_exact_selected_variant_reference_only(self):
        result=self.browse(page=2,search="Steam",product_id=PID)
        self.assertEqual(self.calls,[("catalogue",{"type":"giftcards","page":2,"per_page":20,"q":"Steam"}),
                                     ("product",{"product":PID})])
        self.assertFalse(result["has_more"])
        self.assertFalse(result["coverage_complete"])
        v,=result["detail"]["variants"]
        self.assertEqual((v["product_id"],v["variant_id"],v["supplier_price_usdt"]),(PID,VID,"10.5000"))
        self.assertEqual(v["status"],"reference")
        self.assertIsNone(v["face_amount"]);self.assertIsNone(v["face_currency"]);self.assertIsNone(v["fulfillment"])
        self.assertEqual(v["field_schema"],[{"key":"email","type":"email","required":True}])
        self.assertFalse(v["can_submit"]);self.assertNotIn(KEY,json.dumps(result))

    def test_list_only_no_implicit_details_quote_or_purchase(self):
        result=self.browse()
        self.assertEqual(len(self.calls),1)
        self.assertIsNone(result["detail"]);self.assertTrue(result["has_more"])
        with self.assertRaises(PartnerCatalogError):self.browse(product_id="c"*24)
        self.assertEqual(len(self.calls),2)

    def test_unknown_and_invalid_variant_identity_no_fabrication(self):
        self.detail["variants"][0].update(price=None,available=None,fields=None)
        v,=self.browse(product_id=PID)["detail"]["variants"]
        self.assertEqual(v["status"],"unknown");self.assertIsNone(v["supplier_price_usdt"])
        self.assertIsNone(v["field_schema"])
        self.detail["variants"].append(dict(self.detail["variants"][0]))
        result=self.browse(product_id=PID)["detail"]
        self.assertEqual(result["variants"],[]);self.assertEqual(result["omitted_variants"],2)

    def test_rotation_and_other_store_fail_closed(self):
        with self.assertRaises(AccessDenied):self.browse(shop="999")
        self.assertEqual(self.calls,[])
        self.rotate=True
        with self.assertRaises(AccessDenied):self.browse(product_id=PID)
        self.assertEqual(len(self.calls),1)
