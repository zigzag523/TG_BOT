"""Synthetic only: owner attestation and authenticated GET profile, no payment."""
from dataclasses import replace
from datetime import timedelta
from unittest.mock import patch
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

    def test_rotated_credential_during_secret_lookup_prevents_profile_get(self):
        original=self.secrets.get
        def rotate_during_get(*args,**kwargs):
            value=original(*args,**kwargs)
            ref=self.secrets.put(self.scope(OWNER).user_id,"ypk_fixture_rotated")
            self.scope(OWNER).save_plugin_connection("yupay_reseller",ref)
            return value
        with patch.object(self.secrets,"get",rotate_during_get):
            with self.assertRaisesRegex(ValueError,"operator_changed"):
                self.svc_funding.inspect(OWNER)
        self.assertEqual(self.calls,[])

    def test_owner_changed_during_profile_prevents_attestation(self):
        def changed(request):
            response=self.handle(request)
            self.perms.config=replace(self.config,owner_telegram_id=A)
            return response
        self.svc_funding.transport_factory=lambda key:YuPayMerchantTransport(key,transport=httpx.MockTransport(changed))
        with self.assertRaisesRegex(ValueError,"operator_changed"):
            self.svc_funding.attest(OWNER,self.terms)
        self.assertEqual(self.calls,[("GET","/merchant/v2/me")])
        self.perms.config=self.config
        with self.db.tx(write=False) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM yupay_operator_funding_policies").fetchone()[0],0)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM procurement_entries").fetchone()[0],0)

    def test_confirmation_expiring_during_profile_get_cannot_attest(self):
        profile=self.svc_funding.inspect(OWNER)
        self.now+=timedelta(seconds=299)
        def delayed(request):
            response=self.handle(request)
            self.now+=timedelta(seconds=2)
            return response
        self.svc_funding.transport_factory=lambda key:YuPayMerchantTransport(key,transport=httpx.MockTransport(delayed))
        with self.assertRaisesRegex(ValueError,"profile_changed_or_expired"):
            self.svc_funding.attest(OWNER,self.terms,profile_confirmation=(profile["observed_at"],profile["profile_revision"]))
        self.assertEqual(self.calls,[("GET","/merchant/v2/me")]*2)
        with self.db.tx(write=False) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM yupay_operator_funding_policies").fetchone()[0],0)
