"""Optional Playwright smoke test. Run from repo root with local Chromium."""
import os
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

STATIC = Path("bot/miniapp/static")
offer = dict(game="PUBG Mobile", quantity="60", unit="UC", nominal="60 UC", title="60 UC",
             region="GLOBAL", delivery="direct_topup", platform="mobile", product_type="currency",
             price="90", currency="RUB", provider="FoxReload", stock_known=True, available=True,
             cache_fresh=True, cache_loaded_at=datetime.now(timezone.utc).isoformat())
stats = dict(sync_status="ok", connected=True, loaded=True)
management = dict(shop="7", rows=[
    dict(key="gamesdrop", title="GamesDrop", connected=False, action_game="PUBG Mobile"),
    dict(key="topix", title="Topix", connected=False, action_game="Roblox"),
    dict(key="reloadly", title="Reloadly", connected=True, action_game="Steam"),
])
group = dict(**offer, identity_confirmed=True, confirmed=True, prices_fresh=True,
             offers=[dict(offer, link_ref="v1-" + "a" * 64, source_id="uc60"),
                     dict(offer, provider="YuPay", price="105")])
single = dict(offer, source_id="1", nominal="120 UC", title="120 UC", quantity="120")
catalog = dict(shop="7", gamesdrop_country_supported=True, item_scope="mock", stats={"FoxReload": stats, "YuPay": stats}, groups=[group],
               standalone_offers=[single], unmatched={"FoxReload": [single]})

def smoke(browser, width, theme):
    page = browser.new_page(viewport={"width": width, "height": 800})
    page.set_default_timeout(4000)
    errors, writes, kosell_reads = [], [], []
    page.on("pageerror", lambda error: errors.append(str(error)))
    def route(r):
        url = urlsplit(r.request.url)
        if url.hostname != "local.test":
            return r.abort()
        if url.path == "/":
            return r.fulfill(path=STATIC / "index.html")
        if url.path.startswith("/static/"):
            return r.fulfill(path=STATIC / url.path[8:])
        if r.request.method != "GET":
            writes.append(r.request.post_data_json)
        if url.path == "/api/bootstrap":
            return r.fulfill(json={"dashboard": {"connections": [{"active": True, "id": 7}]}})
        if url.path == "/api/plugins":
            plugins = [dict(key="kosell_rentals", title="KOSell", connected=True,
                            procurement_readiness={"next_step": "Личная аренда"})]
            return r.fulfill(json={"plugins": plugins, "partner_management": management})
        if url.path.startswith("/api/plugins/kosell/"):
            kosell_reads.append(url.path)
        if url.path == "/api/items/cached-search":
            return r.fulfill(json={"connection_id": "7", "items": [{"id": "p42", "name": "60 UC"}]})
        if url.path == "/api/plugins/comparison/item":
            return r.fulfill(json=dict(item_id="p42", scope="mock", version="mock-42", price=150,
                                       title="60 UC", status="APPROVED", commission=10, withdrawal=0,
                                       observed=offer["cache_loaded_at"]))
        if url.path == "/api/plugins/comparison/refresh":
            return r.fulfill(json=dict(shop="7", game=offer["game"], results=[]))
        if url.path == "/api/plugins/comparison":
            game = parse_qs(url.query)["game"][0]
            if game == "Xbox":
                return r.abort()
            return r.fulfill(json=dict(catalog, game=game) if game == offer["game"] else dict(game=game, shop="7"))
        return r.fulfill(json={})
    page.route("**/*", route)
    page.add_init_script("window.Telegram={WebApp:{initData:'mock'}}")
    page.goto("http://local.test/")
    page.evaluate("theme=>document.documentElement.dataset.theme=theme", theme)
    page.click(".nav-item[data-view=plugins]")
    result = page.locator("#provider-comparison-result")
    best = result.locator(".compare-offer-best")
    page.locator("#provider-refresh-report summary").wait_for()
    best.wait_for()
    if os.getenv("SCREENSHOT"):
        page.screenshot(path=f"/tmp/procure-{width}-{theme}.png")
    assert best.bounding_box()["y"] < 650, best.bounding_box()
    assert result.locator(".procurement-more > summary").bounding_box()["y"] < 710
    assert page.locator(".supplier-nav-tabs button:visible").count() == 3
    assert "YuPay" not in result.inner_text()
    def layout():
        assert page.evaluate("document.documentElement.scrollWidth") <= width
        assert not errors, errors
    layout()
    result.locator(".procurement-more > summary").click()
    assert "YuPay" in result.inner_text()
    page.fill("#provider-comparison-filter", "120")
    page.press("#provider-comparison-filter", "Enter")
    assert "Доступный вариант" in result.inner_text()
    assert not best.count() and not result.locator(".comparison-reference-row").count()
    page.click("#provider-advanced-filters > summary")
    page.select_option("#provider-comparison-stock", "out")
    assert "Нет совпадений" in result.inner_text()
    page.click("#provider-comparison-reset")
    best.wait_for()
    page.click("#provider-advanced-filters > summary")
    page.click("#supplier-item-panel > details > summary")
    page.fill("#supplier-item-panel input", "60 UC")
    page.click("[data-search]")
    page.click("[data-item='0']")
    page.select_option("#supplier-item-panel select", "0")
    page.click("[data-link]")
    # A local link alone must not opt the shop into preview routes.
    panel = page.locator("#supplier-item-panel")
    preview = panel.locator(".workflow-step[role=status]").inner_text()
    assert "Привяжите SKU и разрешите его для расчёта" in preview
    assert "Автозакупка и выдача отключены" in preview
    assert all(text in panel.inner_text() for text in ["p42", "uc60", "Оценочная маржа", "Разрешить для расчёта"])
    assert not any("routes" in body for body in writes)
    layout()
    page.click("#supplier-tab-connections")
    page.click("[data-partner=gamesdrop] summary")
    page.fill("[data-country]", "DE")
    page.click("[data-partner=topix] summary")
    key = page.locator("[data-partner=topix] input[type=password]")
    key.fill("draft-mock")
    layout()
    for game in ("Steam", "Xbox"):
        page.click("#supplier-tab-compare")
        page.select_option("#provider-compare-game", game)
        result.get_by_text("Нет сохранённых цен" if game == "Steam" else "Не удалось прочитать", exact=False).wait_for()
        page.click("#supplier-tab-connections")
        assert key.input_value() == "draft-mock"
        assert page.locator("[data-partner]").count() == 3
    page.click("[data-partner=reloadly] summary")
    page.click("[data-partner=reloadly] [data-action=refresh]")
    page.wait_for_function("!document.querySelector('[data-partner=reloadly]').dataset.busy")
    assert writes == [dict(shop="7", game=offer["game"]),
                      dict(scope="mock", game=offer["game"], item_id="p42"),
                      dict(action="refresh", provider="reloadly", shop="7", game="Steam")], writes
    assert key.input_value() == "draft-mock"
    assert page.input_value("[data-country]") == "DE"
    page.click("#supplier-tab-orders")
    assert "недоступны" in page.inner_text("#supplier-orders")
    assert not kosell_reads
    page.click("#supplier-show-tools")
    page.get_by_text("Подписка Offline", exact=True).wait_for()
    assert "/api/plugins/kosell/catalog" in kosell_reads
    assert "/api/plugins/kosell/offline/catalog" in kosell_reads
    assert len(writes) == 3
    assert page.locator("#kosell-panel[open]").is_visible()
    layout()
    page.click("#provider-connections summary")
    assert "Личная аренда" in page.inner_text("#plugin-list")
    print(width, theme, "OK")
    page.close()

if __name__ == "__main__":
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("CHROMIUM", "/usr/bin/chromium"))
        for width in (360, 390):
            for theme in ("dark", "light"):
                smoke(browser, width, theme)
        browser.close()
