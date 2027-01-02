import asyncio
from types import SimpleNamespace as NS
from unittest.mock import patch
import httpx
import pytest
from core.permissions import AccessDenied, Feature
from modules.foxreload_product_catalogue import browse_foxreload_products

KEY = 'fox-offline-example-key'


def fixture():
    connection = dict(status='active',secret_ref='old-ref')
    store = NS(user_id=1,status='active',playerok_account_id='seller',credentials_ref='seller-ref')
    scope = NS(connection_id=2,user_id=1,get_connection=lambda _:store,get_plugin_connection=lambda _:connection)
    ctx = NS(team_role=None,user_id=1,telegram_id=1,enabled_features={Feature.PLUGINS},scope=scope)
    return ctx,connection,NS(get=lambda *_:KEY)


def test_documented_non_game_category_and_exact_read():
    ctx,connection,secrets = fixture()
    calls=[]
    async def transport(req):
        calls.append(req)
        assert req.method=='GET' and req.headers['X-API-Key']==KEY
        if req.url.path=='/api/categories/':
            return httpx.Response(200,json=dict(items=[dict(id='software',name='Software')],nextCursor='more'))
        assert req.url.path=='/api/products/' and req.url.params['category_id_or_slug']=='software'
        return httpx.Response(200,json=dict(items=[dict(id='sku',name='License',price='125.50',currency='RUB',quantity=3),
                                                      dict(id='sku2',name='No stock data',price='1')],nextCursor=None))
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
            with patch('modules.plugin_manager._shared_http_client',return_value=client), patch('modules.plugin_manager._foxreload_wait_global_rate_slot',return_value=None):
                return await browse_foxreload_products(ctx,secrets,shop='2',category_id='software',reauthorize=lambda:ctx)
    result=asyncio.run(run()); assert len(calls)==2 and result['has_more'] and not result['coverage_complete']
    a,b=result['detail']['products']; assert a['supplier_price_rub']=='125.50' and a['stock']==3
    assert b['supplier_price_rub'] is None and b['reported_availability'] is None
    assert not a['can_submit'] and a['face_amount'] is None


def test_rotate_during_rate_wait_never_sends_key():
    ctx,connection,secrets = fixture()
    async def slot(): connection['secret_ref']='new-ref'
    async def run():
        with patch('modules.plugin_manager._foxreload_wait_global_rate_slot',side_effect=slot), patch('modules.plugin_manager._shared_http_client') as client:
            with pytest.raises(AccessDenied):
                await browse_foxreload_products(ctx,secrets,shop='2',reauthorize=lambda:ctx)
            client.assert_not_called()
    asyncio.run(run())


def test_same_reference_key_changed_during_rate_wait():
    ctx,connection,secrets = fixture()
    async def slot(): secrets.get=lambda *_:'new-fox-fixture-key'
    async def run():
        with patch('modules.plugin_manager._foxreload_wait_global_rate_slot',side_effect=slot), patch('modules.plugin_manager._shared_http_client') as client:
            with pytest.raises(AccessDenied):
                await browse_foxreload_products(ctx,secrets,shop='2',reauthorize=lambda:ctx)
            client.assert_not_called()
    asyncio.run(run())
