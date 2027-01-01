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
    from PlayerokAPI.types import ItemSale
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
        async def sales(item_id,status,*,limit):
            calls.append((item_id,status,limit))
            return SimpleNamespace(items=[ItemSale.from_dict(sale)],has_next_page=True)
        c=PlayerokClient(SimpleNamespace(get_me=get_me,graphql=SimpleNamespace(execute=execute),
            items=SimpleNamespace(sales=sales)),None)
        await c.whoami()
        report=await c.get_procurement_paid_evidence_availability(deal,expected_item=item,expected_account="seller")
        assert report.item_sale_exact_join and report.item_sale_explicit_paid_at and report.item_sale_coverage_partial
        assert not report.has_explicit_paid_at and not report.has_explicit_currency and not report.can_submit
        assert "private" not in repr(report)
        assert calls==[(item,"PAID",1)]
        raw["item"]["user"]={"id":"different-seller"}
        with pytest.raises(ValueError,match="paid_evidence_scope"):
            await c.get_procurement_paid_evidence_availability(deal,expected_item=item,expected_account="seller")
        assert calls==[(item,"PAID",1)]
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
