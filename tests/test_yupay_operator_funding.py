"""Synthetic only: owner attestation and authenticated GET profile, no payment."""
from dataclasses import replace
import httpx

from core.permissions import AccessDenied
from modules.yupay_operator_funding import OperatorFunding, FundingAttestation
from plugins.yupay_merchant_transport import YuPayMerchantTransport
from tests.test_bot_service import ServiceBase
from tests.base import A, OWNER


class TestOperatorFunding(ServiceBase):
    def setUp(self):
        super().setUp()
        uid=self.scope(OWNER).user_id
        self.ref=self.secrets.put(uid,"ypk_fixture_operator")
        self.scope(OWNER).save_plugin_connection("yupay_reseller",self.ref)
        self.calls=[]
        self.merchant="merchant-xyz";self.deposit="6.00";self.rotate=False
        self.svc_funding=OperatorFunding(self.perms,self.secrets,transport_factory=lambda key:
            YuPayMerchantTransport(key,transport=httpx.MockTransport(self.handle)))
        self.terms=FundingAttestation("SYNTHETIC-REF","6.00",60001,10,100,50,200,
            int(self.now.timestamp())+3600,"external_funding_received_and_checked_full_deposit")

    def handle(self,request):
        self.calls.append((request.method,request.url.path))
        self.assertEqual(request.method,"GET")
        self.assertEqual(request.url.path,"/merchant/v2/me")
        if self.rotate:
            ref=self.secrets.put(self.scope(OWNER).user_id,"ypk_fixture_rotated")
            self.scope(OWNER).save_plugin_connection("yupay_reseller",ref)
        return httpx.Response(200,json={"merchant_id":self.merchant,"status":"active","balance_usd":self.deposit})

    def test_owner_only_verified_rate_replay_no_credit(self):
        with self.assertRaises(AccessDenied):
            self.svc_funding.inspect(A)
        with self.assertRaises(AccessDenied):
            self.svc_funding.attest(A,self.terms)
        self.assertEqual(self.calls,[])
        profile=self.svc_funding.inspect(OWNER)
        self.assertEqual((profile["merchant_id"],profile["balance_usd"],profile["can_submit"]),("merchant-xyz","6.00",False))
        first=self.svc_funding.attest(OWNER,self.terms)
        self.assertEqual(first["fx_rub_per_usd"],"100.0016666667")
        self.assertEqual(self.svc_funding.attest(OWNER,self.terms),first)
        fx,fees=self.svc_funding.quote_inputs(self.svc_funding.current())
        self.assertEqual((fx.source,fx.rub_per_unit,fees.funding_in_fx,fees.funding_minor),
                         ("verified_funding","100.0016666667",True,0))
        with self.db.tx(write=False) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM yupay_operator_funding_policies").fetchone()[0],1)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM procurement_entries").fetchone()[0],0)
        with self.assertRaises(ValueError):
            self.svc_funding.attest(OWNER,replace(self.terms,paid_rub_minor=60002))

    def test_unknown_mixed_deposit_or_key_rotation_blocks(self):
        self.deposit="7.00"
        with self.assertRaisesRegex(ValueError,"deposit_provenance"):
            self.svc_funding.attest(OWNER,self.terms)
        self.deposit="6.00"
        self.rotate=True
        with self.assertRaisesRegex(ValueError,"operator_changed"):
            self.svc_funding.attest(OWNER,self.terms)
        self.rotate=False
        self.svc_funding.attest(OWNER,self.terms)
        self.rotate=True
        with self.assertRaisesRegex(ValueError,"operator_changed"):
            self.svc_funding.inspect(OWNER)
        with self.assertRaisesRegex(ValueError,"funding_not_current"):
            self.svc_funding.current()
