"""Documented SDK response lacks crucial explicit evidence; never default it."""
from playerok.payment_evidence import paid_evidence_availability

def test_pinned_deal_projection_reports_real_gaps_without_disclosing_values():
    raw={"id":"deal-fixture","direction":"OUT","status":"PAID","item":{"__typename":"MyItem","id":"item-fixture"},
         "user":{"id":"secret-buyer"},"chat":{"id":"secret-chat"},"quantity":None,
         "createdAt":"2026-12-01T00:00:00Z","completedAt":"2026-12-01T00:01:00Z",
         "transaction":{"id":"secret-transaction","value":"100","operation":"SELL","status":"PENDING"}}
    result=paid_evidence_availability(raw,expected_account="seller",expected_item="item-fixture",expected_deal="deal-fixture")
    assert result.exact_own_out_paid and result.has_transaction_id and result.has_transaction_amount
    assert set(result.missing)=={"has_explicit_paid_at","has_explicit_currency","has_explicit_seller_id","transaction_status_confirmed"}
    assert not result.can_submit and result.has_transaction_status and not result.transaction_status_confirmed
    assert "secret-" not in repr(result)
    complete=raw|{"paidAt":"2026-12-01T00:00:01Z","item":raw["item"]|{"user":{"id":"seller"}},
                  "transaction":raw["transaction"]|{"currency":"RUB","status":"CONFIRMED"}}
    # Even a complete shape does not prove the payment contract/semantics.
    result=paid_evidence_availability(complete,expected_account="seller",expected_item="item-fixture",expected_deal="deal-fixture")
    assert result.missing==() and result.transaction_status_confirmed and not result.can_submit
    conflicting=complete|{"item":complete["item"]|{"user":{"id":"other-seller"}}}
    result=paid_evidence_availability(conflicting,expected_account="seller",expected_item="item-fixture",expected_deal="deal-fixture")
    assert not result.exact_own_out_paid and not result.has_explicit_seller_id and not result.can_submit

def test_missing_quantity_and_wrong_scope_fail():
    result=paid_evidence_availability({"id":"other"},expected_account="seller",expected_item="item",expected_deal="deal")
    assert not result.exact_own_out_paid and not result.has_explicit_single_quantity and not result.can_submit


def test_real_adapter_uses_only_known_projection_and_own_exact_deal():
    import asyncio
    from types import SimpleNamespace
    import pytest
    from playerok.client import PlayerokClient
    async def scenario():
        deal="00000000-0000-4000-8000-000000000002"
        item="00000000-0000-4000-8000-000000000001"
        raw={"id":deal,"direction":"OUT","status":"PAID","item":{"__typename":"MyItem","id":item},
             "user":{"id":"buyer"},"chat":{"id":"chat"},"quantity":None,
             "transaction":{"id":"transaction","value":"80","fee":"20","operation":"SELL"}}
        async def get_me():
            return SimpleNamespace(id="seller")
        async def execute(query,variables,operation_name=None,auth=False):
            assert variables=={"id":deal} and auth is True
            assert "paidAt" not in query and "currency" not in query
            return {"deal":raw}
        c=PlayerokClient(SimpleNamespace(get_me=get_me,graphql=SimpleNamespace(execute=execute)),None)
        with pytest.raises(ValueError):
            await c.get_procurement_paid_evidence_availability(deal,expected_item=item,expected_account="seller")
        await c.whoami()
        report=await c.get_procurement_paid_evidence_availability(deal,expected_item=item,expected_account="seller")
        assert report.exact_own_out_paid and not report.can_submit and not report.has_explicit_paid_at
        raw["item"]["__typename"]="Item"
        with pytest.raises(ValueError):
            await c.get_procurement_paid_evidence_availability(deal,expected_item=item,expected_account="seller")
    asyncio.run(scenario())


def test_documented_items_sales_exact_match_is_only_timestamp_corroboration():
    import asyncio
    from types import SimpleNamespace
    import pytest
    from playerok.client import PlayerokClient
    async def scenario():
        deal="00000000-0000-4000-8000-000000000002"
        item="00000000-0000-4000-8000-000000000001"
        raw={"id":deal,"direction":"OUT","status":"PAID","item":{"__typename":"MyItem","id":item},
             "user":{"id":"buyer-private"},"chat":{"id":"chat-private"},"quantity":None,
             "transaction":{"id":"tx-private","value":"80","operation":"SELL"}}
        sale={"id":deal,"status":"PAID","buyer":{"id":"buyer-private"},"quantity":None,
              "paidAt":"2026-12-01T00:00:00Z","item":{"price":"100","rawPrice":"110"}}
        calls=[]
        async def get_me():
            return SimpleNamespace(id="seller")
        async def execute(query,variables,operation_name=None,auth=False):
            assert auth and variables=={"id":deal}
            return {"deal":raw}
        async def sales(service,path,*,path_params,params,auth):
            from PlayerokAPI.common.endpoints import Service
            assert service==Service.BFF and path=="/item/{id}/deals" and auth and params["cursor"] is None
            calls.append((path_params["id"],params["status"],params["limit"]))
            return {"items":[{"id":"first-other-sale"},sale],"nextCursor":"next-private"}
        c=PlayerokClient(SimpleNamespace(get_me=get_me,graphql=SimpleNamespace(execute=execute),
            rest=SimpleNamespace(get=sales)),None)
        await c.whoami()
        report=await c.get_procurement_paid_evidence_availability(deal,expected_item=item,expected_account="seller")
        assert report.item_sale_exact_join and report.item_sale_explicit_paid_at and report.item_sale_coverage_partial
        assert not report.has_explicit_paid_at and not report.has_explicit_currency and not report.can_submit
        assert "private" not in repr(report)
        assert calls==[(item,"paid",20)]
        raw["item"]["user"]={"id":"different-seller"}
        with pytest.raises(ValueError,match="paid_evidence_scope"):
            await c.get_procurement_paid_evidence_availability(deal,expected_item=item,expected_account="seller")
        assert calls==[(item,"paid",20)]
        del raw["item"]["user"]
        sale["id"]="different"
        report=await c.get_procurement_paid_evidence_availability(deal,expected_item=item,expected_account="seller")
        assert report.item_sale_probe=="no_exact_match" and not report.item_sale_explicit_paid_at
        sale["id"]=deal; sale["buyer"]={"id":"wrong"}
        report=await c.get_procurement_paid_evidence_availability(deal,expected_item=item,expected_account="seller")
        assert not report.item_sale_exact_join
        sale["buyer"]={"id":"buyer-private"}; del sale["quantity"]
        report=await c.get_procurement_paid_evidence_availability(deal,expected_item=item,expected_account="seller")
        assert not report.item_sale_exact_join and not report.can_submit
    asyncio.run(scenario())

def test_exact_transaction_detail_corroborates_amount_owner_and_fee_without_currency_inference():
    from playerok.payment_evidence import with_transaction_detail
    from PlayerokAPI.types import Transaction
    tx="00000000-0000-4000-8000-000000000004"
    raw={"id":"deal","direction":"OUT","status":"PAID","item":{"__typename":"MyItem","id":"item"},
         "user":{"id":"buyer-private"},"chat":{"id":"chat-private"},"quantity":None,
         "transaction":{"id":tx,"value":"80.00","operation":"SELL","status":"CONFIRMED"}}
    base=paid_evidence_availability(raw,expected_account="seller",expected_item="item",expected_deal="deal")
    detail={"id":tx,"value":"80","fee":"20","operation":"SELL","status":"CONFIRMED","user":{"id":"seller"}}
    report=with_transaction_detail(base,Transaction.from_dict(detail),raw,expected_account="seller")
    assert report.transaction_detail_exact_join and report.transaction_detail_owner_match and report.transaction_detail_fee_present
    assert not report.transaction_detail_explicit_currency and not report.has_explicit_currency and not report.can_submit
    assert tx not in repr(report) and "buyer-private" not in repr(report)
    for changed in ({"id":"other"},{"value":"81"},{"user":{"id":"other"}},{"status":"FAILED"}):
        report=with_transaction_detail(base,Transaction.from_dict(detail|changed),raw,expected_account="seller")
        assert report.transaction_detail_probe=="no_exact_match" and not report.transaction_detail_exact_join

def test_actual_client_optional_transaction_probe_and_guard_after_rate_admission():
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from core.connections import ClientForbidden
    from PlayerokAPI.types import Transaction
    from playerok.client import PlayerokClient
    async def scenario():
        deal="00000000-0000-4000-8000-000000000002"
        item="00000000-0000-4000-8000-000000000001"
        tx="00000000-0000-4000-8000-000000000004"
        raw={"id":deal,"direction":"OUT","status":"PAID","item":{"__typename":"MyItem","id":item},
             "user":{"id":"buyer-private"},"chat":{"id":"chat-private"},"quantity":None,
             "transaction":{"id":tx,"value":"80","operation":"SELL","status":"CONFIRMED"}}
        transaction=Transaction.from_dict({"id":tx,"value":"80","fee":"20","operation":"SELL",
                                         "status":"CONFIRMED","user":{"id":"seller"}})
        tx_read=AsyncMock(return_value=transaction)
        execute=AsyncMock(return_value={"deal":raw})
        c=PlayerokClient(SimpleNamespace(get_me=AsyncMock(return_value=SimpleNamespace(id="seller")),
            graphql=SimpleNamespace(execute=execute),transactions=SimpleNamespace(get=tx_read)),None)
        await c.whoami()
        report=await c.get_procurement_paid_evidence_availability(deal,expected_item=item,expected_account="seller")
        assert report.transaction_detail_probe=="matched" and not report.transaction_detail_explicit_currency
        tx_read.assert_awaited_once_with(tx)
        tx_read.reset_mock()
        revoked=False
        count=0
        original=c._reserve_api_slot
        async def wait():
            nonlocal revoked,count
            count+=1
            await original()
            if count==2:
                revoked=True
        c._reserve_api_slot=wait
        def guard():
            if revoked:raise ClientForbidden("scope changed")
        report=await c.get_procurement_paid_evidence_availability(deal,expected_item=item,expected_account="seller",before_read=guard)
        assert report.transaction_detail_probe=="forbidden"
        tx_read.assert_not_awaited()
    asyncio.run(scenario())


def test_item_sale_diagnostic_distinguishes_budget_expiry_before_and_after_dispatch():
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from playerok.client import PlayerokClient
    async def scenario():
        deal="00000000-0000-4000-8000-000000000002"
        item="00000000-0000-4000-8000-000000000001"
        raw={"id":deal,"direction":"OUT","status":"PAID","item":{"__typename":"MyItem","id":item},
             "user":{"id":"buyer"},"chat":{"id":"chat"},"quantity":None}
        async def stall(*args,**kwargs):
            await asyncio.Future()
        sale=AsyncMock(side_effect=stall)
        c=PlayerokClient(SimpleNamespace(get_me=AsyncMock(return_value=SimpleNamespace(id="seller")),
            graphql=SimpleNamespace(execute=AsyncMock(return_value={"deal":raw})),rest=SimpleNamespace(get=sale)),None)
        await c.whoami()
        original=c._reserve_api_slot
        count=0
        async def admission():
            nonlocal count
            count+=1
            if count==2: await stall()
            await original()
        c._reserve_api_slot=admission
        report=await c.get_procurement_paid_evidence_availability(deal,expected_item=item,expected_account="seller")
        assert report.item_sale_probe=="admission_timeout" and not report.can_submit
        sale.assert_not_awaited()
        c._reserve_api_slot=original
        report=await c.get_procurement_paid_evidence_availability(deal,expected_item=item,expected_account="seller")
        assert report.item_sale_probe=="read_timeout" and not report.can_submit
        sale.assert_awaited_once()
    asyncio.run(scenario())


def test_authenticated_exact_listing_owner_probe_does_not_infer_payment():
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    import pytest
    from core.connections import ClientForbidden
    from playerok.client import PlayerokClient
    async def scenario():
        deal="00000000-0000-4000-8000-000000000002"
        item="00000000-0000-4000-8000-000000000001"
        raw={"id":deal,"direction":"OUT","status":"CONFIRMED","item":{"__typename":"MyItem","id":item},
             "user":{"id":"private-buyer"},"chat":{"id":"private-chat"},"quantity":None}
        listing={"__typename":"MyItem","id":item,"user":{"id":"private-seller"}}
        calls=[]
        async def execute(query,variables,operation_name=None,auth=False):
            assert auth is True
            calls.append(operation_name)
            if operation_name=="Deal":
                assert variables=={"id":deal}
                return {"deal":raw}
            assert operation_name=="Item" and variables=={"id":item}
            assert "user { id }" in query
            assert all(key not in query for key in ("description","dataFields","dataMask","paidAt","currency"))
            return {"item":listing}
        full_get=AsyncMock()
        c=PlayerokClient(SimpleNamespace(get_me=AsyncMock(return_value=SimpleNamespace(id="private-seller")),
            graphql=SimpleNamespace(execute=execute),items=SimpleNamespace(get=full_get)),None)
        await c.whoami()
        report=await c.get_procurement_paid_evidence_availability(deal,expected_item=None,expected_account="private-seller")
        assert calls==["Deal","Item"] and report.listing_owner_probe=="matched" and report.listing_owner_exact_match
        assert not report.exact_own_out_paid and not report.has_explicit_seller_id
        assert not report.has_explicit_currency and not report.has_explicit_paid_at and not report.can_submit
        assert "private-" not in repr(report)
        full_get.assert_not_awaited()
        listing.pop("user")
        report=await c.get_procurement_paid_evidence_availability(deal,expected_item=item,expected_account="private-seller")
        assert report.listing_owner_probe=="missing_owner" and not report.listing_owner_exact_match
        listing["user"]={"id":"other-owner"}
        with pytest.raises(ValueError,match="paid_evidence_scope"):
            await c.get_procurement_paid_evidence_availability(deal,expected_item=item,expected_account="private-seller")
        listing["user"]={"id":"private-seller"}
        listing["id"]="wrong"
        with pytest.raises(ValueError,match="paid_evidence_scope"):
            await c.get_procurement_paid_evidence_availability(deal,expected_item=item,expected_account="private-seller")
        listing["id"]=item
        # Existing explicit owner does not trigger redundant lookup.
        raw["item"]["user"]={"id":"private-seller"}
        calls.clear()
        report=await c.get_procurement_paid_evidence_availability(deal,expected_item=item,expected_account="private-seller")
        assert calls==["Deal"] and report.has_explicit_seller_id and report.listing_owner_probe=="not_checked"
        del raw["item"]["user"]
        # Authorization guard is checked after admission, not just before scheduling.
        count=0
        async def admission():
            nonlocal count
            count+=1
        c._reserve_api_slot=admission
        def guard():
            if count>1: raise ClientForbidden("scope changed")
        calls.clear()
        report=await c.get_procurement_paid_evidence_availability(deal,expected_item=item,expected_account="private-seller",before_read=guard)
        assert calls==["Deal"] and report.listing_owner_probe=="forbidden" and not report.listing_owner_exact_match
    asyncio.run(scenario())
