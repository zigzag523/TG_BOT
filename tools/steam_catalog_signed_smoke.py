"""Independent signed actual-server browser test fixture, not live provider traffic."""
import asyncio, json, os, socket, unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import urlsplit
import httpx
from aiohttp.test_utils import TestClient, TestServer
from bot.miniapp.server import create_app
from bot.services.plugin_ops import PluginOpsMixin
from config import Config
from modules.plugin_manager import PluginManager
from modules.steamru_gifts import SteamRuGifts
from plugins.g2bulk_steam import SteamGifts
from tests.test_miniapp_server import TOKEN, signed_init_data

CONNECT=socket.socket.connect
def local_only(sock,address):
    if isinstance(address,tuple) and address[0] not in ('127.0.0.1','::1','localhost'):
        raise AssertionError('external socket blocked')
    return CONNECT(sock,address)
class SteamBrowser(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.calls=[];self.browser_calls=[];self.errors=[];self.writes=[];self.responses={};self.now=100
        self.secret_store=Mock();self.secret_store.get.return_value=json.dumps(['synthetic-key-not-real','synthetic-secret-not-real'])
        self.connection={'status':'active','secret_ref':'revision-a'}
        self.scope=SimpleNamespace(user_id=10,connection_id=11,get_plugin_connection=Mock(side_effect=lambda key:self.connection if key==f'steamru_{self.scope.connection_id}' else None))
        self.role=None;self.delay=asyncio.Event();self.delayed=asyncio.Event()
        def handle(req):
            self.calls.append((req.url.host,req.method,req.url.path,dict(req.url.params)))
            self.assertEqual(req.method,'GET')
            if req.url.host in self.responses:
                return self.responses[req.url.host]
            if req.url.host=='api.steam.ru':
                self.assertIn('X-Reseller-Key',req.headers)
                game=dict(app_id=42,name='Example Steam')
                key=dict(app_id=42,option_id=7,name='DLC',content_kind='dlc',platform='steam',region='GLOBAL',countries=['KG','KZ'],excluded_countries=['KZ'],price_usd=8.5,stock=0,min_quantity=1,max_quantity=0)
                if req.url.path.endswith(('/gifts','/keys')):
                    data=dict(games=[key if req.url.path.endswith('/keys') else game],page=1,per_page=24,total=1,total_pages=1)
                elif '/keys/' in req.url.path:
                    data=dict(**game,variants=[key])
                else:
                    data=dict(**game,editions=[dict(edition='base-ru',name='Base',regions=[dict(code='CIS',countries=['KG','KZ'],price_usd=9.889),dict(code='TR',countries=['TR'],price_usd=7.5)])])
                return httpx.Response(200,json=dict(ok=True,data=data))
            self.assertEqual(req.url.host,'api.g2bulk.com');self.assertFalse(set(req.headers)&{'authorization','cookie','x-api-key'})
            game=dict(appid=42,name='Example Steam',available=None)
            return httpx.Response(200,json=dict(success=True,games=[game],page=1,limit=24,has_more=False) if req.url.path.endswith('/games') else dict(success=True,game=game,prices_checked_at=None,currency='USD',editions=[dict(name='Base',sub_id=1,regions=[dict(region='TR',price=14.935)]),dict(name='Plus',sub_id=2,regions=[dict(region='US',price=27)])]))
        service=PluginOpsMixin();service.plugin_manager=PluginManager(None,self.secret_store)
        service.plugin_manager.steamru_gifts=SteamRuGifts(self.secret_store,transport=httpx.MockTransport(handle),clock=lambda:self.now)
        service.plugin_manager.steam_gifts=SteamGifts(transport=httpx.MockTransport(handle),clock=lambda:self.now)
        service.perms=SimpleNamespace(team_role_for=lambda actor:self.role,authorize=Mock(side_effect=lambda actor,feature:SimpleNamespace(telegram_id=actor,user_id=10,scope=self.scope,team_role=self.role)))
        config=Config(db_path=':memory:',owner_telegram_id=1,license_pepper='p'*32,telegram_bot_token=TOKEN,rate_limit_requests=100)
        self.http=TestClient(TestServer(create_app(config,service)));await self.http.start_server();self.addAsyncCleanup(self.http.close)
    async def open_browser(self,width=390,theme='light'):
        from playwright.async_api import async_playwright
        pw=await async_playwright().start();self.addAsyncCleanup(pw.stop)
        browser=await pw.chromium.launch(executable_path=os.environ.get('CHROMIUM','/usr/bin/chromium'),args=['--no-sandbox','--disable-dev-shm-usage','--disable-background-networking']);self.addAsyncCleanup(browser.close)
        page=await browser.new_page(viewport=dict(width=width,height=844 if width==390 else 800),is_mobile=True,has_touch=True,reduced_motion='reduce');page.set_default_timeout(10000)
        page.on('pageerror',lambda err:self.errors.append(str(err)))
        await page.add_init_script('window.Telegram={WebApp:{initData:'+json.dumps(signed_init_data(777))+'}};')
        origin=str(self.http.make_url('/').origin())
        async def route(r):
            u=urlsplit(r.request.url);path=u.path
            if f'{u.scheme}://{u.netloc}'!=origin:return await r.abort()
            if r.request.method!='GET':self.writes.append((path,r.request.method));return await r.abort()
            if '/steam-gifts' in path or '/steam-keys' in path:
                self.browser_calls.append((path,u.query))
                if 'search=Delayed' in u.query:
                    response=await r.fetch();self.delayed.set();await self.delay.wait();return await r.fulfill(response=response)
                return await r.continue_()
            if path=='/api/bootstrap':return await r.fulfill(json={'user':{},'dashboard':{'features':['plugins'],'connections':[{'active':True,'id':self.scope.connection_id}]}})
            if path=='/api/plugins':return await r.fulfill(json={'plugins':[{'key':'steamru','title':'Steam.ru','connected':True}],'partner_management':{'shop':str(self.scope.connection_id),'rows':[{'key':'steamru','connected':True}]}})
            if path=='/api/plugins/comparison':return await r.fulfill(json={'shop':str(self.scope.connection_id),'game':'Steam'})
            if path.startswith('/api/'):return await r.fulfill(status=404,json={})
            return await r.continue_()
        await page.route('**/*',route);await page.goto(origin+'/');await page.evaluate('theme=>document.documentElement.dataset.theme=theme',theme);await page.click('.nav-item[data-view=plugins]');return page

    async def check(self,width,theme):
        page=await self.open_browser(width,theme)
        host=page.locator('#steam-gifts');await host.locator('summary').click()
        self.assertFalse(self.calls)
        await host.locator('form button').click();await host.locator('[data-game]').wait_for()
        self.assertIn('Наличие неизвестно',await host.inner_text())
        await host.locator('[data-game]').click();await host.get_by_text('14.935 USD',exact=True).wait_for()
        self.assertEqual(self.calls[0][3].get('search'),None)
        await host.locator('[name=provider]').select_option('steamru');self.assertEqual(await host.locator('[data-game]').count(),0)
        await host.locator('[name=query]').fill('Example');await host.locator('form button').click();await host.locator('[data-game]').click()
        await host.get_by_text('9.889 USD',exact=True).wait_for();self.assertIn('KG, KZ',await host.inner_text())
        self.assertIn('Проверка цены у поставщика: неизвестно',await host.inner_text())
        await host.locator('[name=provider]').select_option('steamru-keys');await host.locator('form button').click();await host.locator('[data-game]').click()
        await host.get_by_text('Исключения: KZ',exact=True).wait_for();self.assertIn('Остаток по API: 0',await host.inner_text());self.assertIn('Дополнение (DLC)',await host.inner_text())
        self.assertNotIn('9.889 USD',await host.inner_text())
        await host.locator('[name=query]').fill('Delayed');await host.locator('form button').click();await asyncio.wait_for(self.delayed.wait(),10)
        await host.locator('[name=provider]').select_option('g2bulk');self.delay.set();await page.wait_for_timeout(350)
        self.assertEqual(await host.locator('[data-game]').count(),0);self.assertNotIn('DLC',await host.inner_text())
        self.assertEqual(await host.locator('[name=query]').input_value(),'Delayed')
        self.responses['api.g2bulk.com']=httpx.Response(429,headers={'Retry-After':'15'})
        await host.locator('[name=query]').fill('Retry');await host.locator('form button').click();await host.get_by_text('Слишком много запросов.',exact=False).wait_for()
        self.assertEqual(await host.locator('[name=query]').input_value(),'Retry');self.assertEqual(await host.locator('[data-game]').count(),0)
        self.assertEqual(await page.evaluate('document.documentElement.scrollWidth'),width)
        self.assertFalse(self.errors,self.errors);self.assertFalse(self.writes,self.writes)
        self.secret_store.put.assert_not_called();self.secret_store.delete.assert_not_called()
        self.assertTrue(any('/steam-keys/42' in path for path,_ in self.browser_calls))
        self.assertTrue(all(method=='GET' for _,method,_,_ in self.calls))
        print(f'{width} {theme}: signed actual server, 3 catalogs, empty search, stale response, 429, no key write PASS',flush=True)
    async def test_combined_drawer_steam(self):
        page = await self.open_browser(390, "light")
        host = page.locator("#steam-gifts")
        await host.locator("summary").click()
        await host.locator("[name=query]").fill("Delayed")
        await host.locator("form button").click()
        await asyncio.wait_for(self.delayed.wait(), 10)
        toggle = page.locator("[data-more-toggle]")
        await toggle.click()
        await page.locator("[data-more-close]").wait_for()
        await page.wait_for_function("document.activeElement === document.querySelector('[data-more-close]')")
        await page.set_viewport_size({"width": 844, "height": 390})
        await page.wait_for_function("!document.body.classList.contains('menu-open') && !document.querySelector('.workspace-layout').inert")
        await page.set_viewport_size({"width": 390, "height": 844})
        await toggle.click()
        await page.locator("#more-menu [data-view=account]").click()
        await page.wait_for_function("!document.body.classList.contains('menu-open') && !document.querySelector('.workspace-layout').inert")
        self.delay.set()
        await page.click(".nav-item[data-view=plugins]")
        host = page.locator("#steam-gifts")
        await host.locator("summary").click()
        self.assertEqual(await host.locator("[data-game]").count(), 0)
        self.assertEqual(await host.locator("[name=query]").input_value(), "")
        await host.locator("[name=provider]").select_option("steamru-keys")
        await host.locator("form button").click()
        await host.locator("[data-game]").click()
        await host.get_by_text("Исключения: KZ", exact=True).wait_for()
        self.assertEqual(await page.evaluate("document.documentElement.scrollWidth"), 390)
        self.assertFalse(self.errors, self.errors)
        self.assertFalse(self.writes, self.writes)
        self.secret_store.put.assert_not_called()
        self.secret_store.delete.assert_not_called()
        print("Combined drawer rotation/navigation and interrupted Steam read: PASS", flush=True)

    async def test_dark(self): await self.check(360,'dark')
    async def test_light(self): await self.check(390,'light')

if __name__=='__main__':
    with patch.object(socket.socket,'connect',local_only):
        unittest.main()
