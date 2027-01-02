"""Real signed cache response through browser renderer, no supplier traffic."""
import json
import subprocess
import unittest
from tests.test_bot_service import ServiceBase
from tests.test_connected_catalogue_http import SignedConnectedCatalogue as Fixture


class ConnectedProductsUI(ServiceBase, unittest.IsolatedAsyncioTestCase):
    config_overrides=Fixture.config_overrides
    asyncSetUp=Fixture.asyncSetUp
    seed=Fixture.seed
    read=Fixture.read

    async def test_signed_cached_products_render(self):
        response=await self.read(status="available")
        script="""
          import assert from 'node:assert/strict';
          import {readFileSync} from 'node:fs';
          globalThis.window={Telegram:{WebApp:{initData:'signed'}},localStorage:{getItem:()=>null}};
          globalThis.document={getElementById:()=>null};
          const {connectedProductMarkup}=await import('./bot/miniapp/static/js/screens/connected_products.js?v=329');
          const data=JSON.parse(readFileSync(0,'utf8'));
          const now=Date.parse(data.rows[0].observed_at)+1000;
          const html=connectedProductMarkup(data,{shop:data.shop,game:data.game,status:'available',page:1},now);
          assert.match(html,/60 UC/);assert.match(html,/0.90 USD/);assert.match(html,/В наличии/);
          assert.match(html,/Каталог неполный/);assert.doesNotMatch(html,/Самый выгодный|Купить|Справочно: 0.90/);
        """
        run=subprocess.run(["node","--input-type=module","-e",script],input=json.dumps(response),text=True,capture_output=True,timeout=15)
        self.assertEqual(run.returncode,0,run.stderr)
