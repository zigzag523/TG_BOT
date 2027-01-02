"""Strict authenticated single-response listing projection, no network."""
import asyncio
import copy
import types
import pytest
from playerok.procurement_identity import listing_observation

ITEM="00000000-0000-4000-8000-000000000001"
ACCOUNT="acc-42"
RAW={"__typename":"MyItem","id":ITEM,"user":{"id":ACCOUNT},"status":"APPROVED",
     "quantity":None,"deletedAt":None,"game":{"id":"game"},"category":{"id":"category"},
     "obtainingType":{"id":"method"},"name":"private-listing-title","description":"seller description",
     "attributes":{"options":[{"id":"select-1","field":"region","type":"SELECTOR","value":"eu","label":"ignored label"}]}}


def observe(raw):
    return listing_observation(raw,expected_item=ITEM,expected_account=ACCOUNT)


@pytest.mark.parametrize("key,value", [
    ("__typename","Item"),("id","other"),("user",{"id":"other"}),("quantity",{}),
    ("deletedAt","2026-01-01"),("status","BLOCKED"),("attributes",{}),
    ("game",None),("category",None),("obtainingType",None),
    ("attributes",{"options":[{"id":"a","field":"x","type":"TEXT","value":"secret"}]}),
    ("attributes",{"options":[{"id":"a","field":"x","type":"SELECTOR"}]}),
    ("attributes",{"options":[{"id":"a","field":"x","type":"SELECTOR","value":"eu"}]*2}),
])
def test_no_observation_of_incomplete_or_unowned_listing(key,value):
    with pytest.raises(ValueError):
        observe(RAW|{key:value})


def test_explicit_missing_quantity_and_content_are_not_defaults():
    for key in ("quantity","deletedAt","name","description","attributes"):
        raw=RAW.copy();raw.pop(key)
        with pytest.raises(ValueError):
            observe(raw)


def test_revision_pins_content_without_exposing_it_and_status_can_change_to_sold():
    a=observe(RAW)
    assert a.options == (("select-1","region","SELECTOR","eu"),)
    assert "private-listing-title" not in repr(a)
    assert "seller description" not in repr(a)
    assert a.revision == observe(RAW|{"status":"SOLD"}).revision
    assert a.listing_price_minor is None
    priced=observe(RAW|{"price":"1299.00"})
    assert priced.listing_price_minor==129900 and priced.revision==a.revision
    assert observe(RAW|{"price":"1299.001"}).listing_price_minor is None
    for invalid in (True,"NaN","Infinity",-1,0,{},2**54):
        assert observe(RAW|{"price":invalid}).listing_price_minor is None
    assert a.revision != observe(RAW|{"description":"different"}).revision
    b=copy.deepcopy(RAW);b["attributes"]["options"][0]["value"]="us"
    assert a.revision != observe(b).revision


def test_actual_playerok_adapter_uses_one_bounded_query_and_verified_account():
    asyncio.run(_adapter_scenario())


async def _adapter_scenario():
    from playerok.client import PlayerokClient
    async def get_me():
        return types.SimpleNamespace(id=ACCOUNT)
    client=PlayerokClient(types.SimpleNamespace(get_me=get_me),None)
    calls=[]
    async def execute(query, variables, operation_name=None, auth=False):
        calls.append((variables,operation_name,auth))
        assert "price" in query and "dataFields" not in query and "dataMask" not in query and "reveal" not in query.lower()
        return {"item":RAW}
    client._account.graphql=types.SimpleNamespace(execute=execute)
    with pytest.raises(ValueError):
        await client.get_procurement_listing_observation(ITEM,expected_account=ACCOUNT)
    assert calls==[]
    await client.whoami()
    with pytest.raises(ValueError):
        await client.get_procurement_listing_observation(ITEM,expected_account="foreign")
    assert calls==[]
    obs=await client.get_procurement_listing_observation(ITEM,expected_account=ACCOUNT)
    assert obs==observe(RAW)
    assert calls==[({"id":ITEM},"ProcurementListingIdentity",True)]
