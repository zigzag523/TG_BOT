import httpx
from plugins.yupay_merchant_transport import YuPayMerchantTransport
from tests.test_yupay_live_contract import ORDER, CREATE, READ

KEY='ypk_synthetic_key'
PROFILE=dict(merchant_id='operator-1', title='private', status='active', balance_usd='10.00')

def test_fixed_origin_sends_exact_cap_only_after_claim_and_no_retry():
    sent=[]; claimed=[]
    def reply(r):
        assert r.url.host=='api.yupay.uz' and r.headers['Authorization']=='Bearer '+KEY
        sent.append((r.method,r.url.path))
        if r.url.path.endswith('/me'): return httpx.Response(200,json=PROFILE)
        if r.method=='POST':
            assert claimed and b'"max_price":"0.80"' in r.content
            return httpx.Response(201,json=CREATE)
        return httpx.Response(200,json=READ)
    def claim(req,balance):
        assert req==ORDER and balance=='10.00'
        if claimed: return False
        claimed.append(req);return True
    with YuPayMerchantTransport(KEY,transport=httpx.MockTransport(reply)) as t:
        a=t.submit_once(ORDER,expected_merchant='operator-1',claim=claim)
        assert a.state=='pending' and a.pin
        assert t.submit_once(ORDER,expected_merchant='operator-1',claim=claim).state=='not_started'
        assert t.read(ORDER,a.pin,expected_merchant='operator-1').state=='delivered'
    assert sum(method=='POST' for method,_ in sent)==1

def test_wrong_operator_and_timeout_are_fail_closed():
    calls=[]; claimed=[]
    def handler(r):
        calls.append(r.method)
        if r.method=='GET':return httpx.Response(200,json=PROFILE)
        raise httpx.ReadTimeout('test')
    def claim(req,balance):
        if claimed:return False
        claimed.append(req);return True
    with YuPayMerchantTransport(KEY,transport=httpx.MockTransport(handler)) as t:
        assert t.submit_once(ORDER,expected_merchant='different',claim=claim).state=='not_started'
        assert not claimed and 'POST' not in calls
        assert t.submit_once(ORDER,expected_merchant='operator-1',claim=claim).state=='unknown'
        assert t.submit_once(ORDER,expected_merchant='operator-1',claim=claim).state=='not_started'
        assert calls.count('POST')==1
