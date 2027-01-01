"""Public OpenAPI-shaped fixtures, intentionally no undocumented currency/fields echoes."""
from dataclasses import replace
import pytest
from plugins.yupay_live_contract import Request, created, reconcile, declined_without_charge, status_pin, stamp

SKU = '01a042ce-7bf4-7880-83bc-d9688237c93b'
T = '2027-01-01T04:00:00Z'
D = '2027-01-01T04:01:00Z'
CODE = 'SYNTHETIC-PRIVATE-CODE'
ORDER = Request('opaque-order-id', SKU, 'vouchers', '0.80')
CREATE = dict(order_id=ORDER.operation, yupay_order_id='remote-1', sku_id=SKU, status='paid', price_usd='0.7700', balance_usd='12.2300', created_at=T)
READ = {k:v for k,v in CREATE.items() if k != 'balance_usd'} | dict(status='delivered', refunded_usd='0.00', paid_at=T, delivered_at=D, failure_reason=None, delivery=dict(artifact_kind='voucher_code', artifact={'code': CODE}, delivered_at=D), timeline=[])


def test_documented_create_and_delivery_no_currency_or_fields_echo():
    pin = created(ORDER, 201, CREATE)
    assert pin.charged_usd == '0.77'
    observed = reconcile(ORDER, pin, 200, READ)
    assert observed.state == 'delivered' and observed.artifact_digest
    assert CODE not in repr(observed)
    assert 'max_price' in ORDER.body() and ORDER.body()['max_price'] == '0.80'
    assert 'fields' not in ORDER.body()


@pytest.mark.parametrize('change', [dict(price_usd='0.81'), dict(order_id='wrong'), dict(sku_id='wrong'), dict(currency='RUB'), dict(fields={'player_id':'42'}), dict(price_usd=0.77), dict(price_usd='0.771'), dict(created_at='not-a-time')])
def test_create_rejects_contradictions(change):
    with pytest.raises(ValueError):
        created(ORDER, 201, CREATE | change)


@pytest.mark.parametrize('change', [dict(yupay_order_id='other'), dict(price_usd='0.78'), dict(order_id='other'), dict(refunded_usd='0.01'), dict(delivery={'artifact_kind':'voucher_code','artifact':{'codes':['a','b']}, 'delivered_at':D}), dict(delivery={'artifact_kind':'topup_receipt','artifact':{'status':'completed'}, 'delivered_at':D})])
def test_status_conflicts_hold(change):
    assert reconcile(ORDER, created(ORDER,201,CREATE), 200, READ|change).state == 'unknown'


def test_explicit_full_refund_and_pending_unknown():
    pin = created(ORDER,201,CREATE)
    failed = READ | dict(status='failed', delivered_at=None, delivery=None, refunded_usd='0.77', failure_reason='fulfillment_failed_refunded')
    assert reconcile(ORDER,pin,200,failed).state == 'refunded'
    assert reconcile(ORDER,pin,200,failed | {'refunded_usd':'0.10'}).state == 'unknown'
    assert reconcile(ORDER,pin,200,failed | {'status':'fulfilling'}).state == 'unknown'
    assert reconcile(ORDER,pin,200,failed | {'status':'new-status'}).state == 'unknown'
    assert reconcile(ORDER,pin,404,{}).state == 'unknown'


def test_rfc7807_price_changed_not_exact_fixture_dictionary():
    error = dict(type='https://app.yupay.uz/errors/invalid', title='Changed', status=422, code='price_changed', detail='price changed', current_price='0.81')
    assert declined_without_charge(ORDER,422,error)
    assert not declined_without_charge(ORDER,422,error | {'current_price':'0.79'})
    assert not declined_without_charge(ORDER,422,error | {'order_id':ORDER.operation})
    assert not declined_without_charge(ORDER,422,dict(code='price_changed',status=422))


def test_topup_request_and_delivery_bound_to_same_local_recipient():
    order = replace(ORDER,section='topups',recipient=(('player_id','12345'),))
    pin = created(order,201,CREATE)
    assert order.body()['fields'] == {'player_id':'12345'}
    receipt = READ | dict(delivery=dict(artifact_kind='topup_receipt',artifact={'status':'completed'},delivered_at=D))
    assert reconcile(order,pin,200,receipt).state == 'delivered'
    assert reconcile(replace(order,recipient=(('player_id','54321'),)),pin,200,receipt).state == 'unknown'
    assert reconcile(order,pin,200,receipt | dict(delivery=dict(artifact_kind='topup_receipt',artifact={'status':'completed','player_id':'54321'},delivered_at=D))).state == 'unknown'


def test_recover_pin_requires_exact_recent_order():
    claimed = int(stamp(T).timestamp())
    assert status_pin(ORDER,200,READ,claimed_at=claimed,now=claimed+30) == created(ORDER,201,CREATE)
    for status, row, when in ((404,READ,claimed),(200,READ|{"order_id":"wrong"},claimed),
                              (200,READ,claimed+120),(200,READ|{"created_at":"2027-01-02T04:00:00Z"},claimed)):
        with pytest.raises(ValueError):
            status_pin(ORDER,status,row,claimed_at=when,now=when+30)
