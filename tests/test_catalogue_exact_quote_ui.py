"""Actual signed preview DTO through the catalogue browser renderer, all provider I/O fake."""
import json
import subprocess
import unittest

from tests.test_bot_service import ServiceBase
from tests.test_yupay_checkout_preview_http import CheckoutPreviewHTTP as BackendFixture


class SignedQuoteUI(ServiceBase, unittest.IsolatedAsyncioTestCase):
    config_overrides = BackendFixture.config_overrides
    client = BackendFixture.client
    asyncSetUp = BackendFixture.asyncSetUp
    save_cache = BackendFixture.save_cache
    provider = BackendFixture.provider
    post = BackendFixture.post

    async def test_signed_preview_renders_exact_quote_without_submit(self):
        # Same real signed endpoint and mocked merchant read as #300.
        result = await self.post()
        script = """
          import assert from 'node:assert/strict';
          import {readFileSync} from 'node:fs';
          globalThis.window={Telegram:{WebApp:{initData:'signed'}},localStorage:{getItem:()=>null}};
          globalThis.document={getElementById:()=>null};
          const {catalogueRows}=await import('./bot/miniapp/static/js/screens/product_catalogue.js?v=302');
          const {exactQuoteSelection,exactQuoteMarkup}=await import('./bot/miniapp/static/js/screens/catalogue_exact_quote.js?v=302');
          const {cache,result,body}=JSON.parse(readFileSync(0,'utf8'));
          const now=Date.parse(body.observed_at)+1000;
          const row=catalogueRows(cache,now)[0], shop=Number(body.shop);
          assert.equal(row.exactVoucher,true);
          const dashboard={can_manage_connections:true,active_connection_status:'active',connections:[{id:shop,active:true,status:'active'}]};
          const selection=exactQuoteSelection(row,dashboard,now);
          for(const key of ['shop','sku_id','section','observed_at'])assert.equal(selection.body[key],body[key]);
          const markup=exactQuoteMarkup(result,body,row,now);
          assert.ok(markup.expiry>now);
          assert.match(markup.html,/Подтверждённая цена/);
          assert.match(markup.html,/0.80 USD/);
          assert.match(markup.html,/80,00 ₽/);
          assert.match(markup.html,/150,00 ₽/);
          assert.match(markup.html,/Ничего не резервируется/);
          assert.doesNotMatch(markup.html,/<button|submit|preview_id/);
        """
        run = subprocess.run(["node", "--input-type=module", "-e", script], timeout=15,
                             capture_output=True, text=True,
                             input=json.dumps(dict(cache=self.cache, result=result, body=self.body)))
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(self.calls, ["/merchant/v2/me", "/merchant/v2/vouchers/roblox"])
        with self.db.tx(write=False) as c:
            self.assertEqual(c.execute("SELECT count(*) FROM yupay_live_manual_intents").fetchone()[0], 0)
            self.assertEqual(c.execute("SELECT count(*) FROM yupay_live_manual_orders").fetchone()[0], 0)
            self.assertEqual(c.execute("SELECT count(*) FROM procurement_entries").fetchone()[0], 1)
