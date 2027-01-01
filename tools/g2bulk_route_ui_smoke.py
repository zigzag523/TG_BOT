"""Mock-only browser check for G2Bulk route labels and local offer links."""
import os
from urllib.parse import urlsplit

from tools.procurement_mobile_smoke import STATIC, offer, stats

a, b = "v1-" + "a" * 64, "v1-" + "b" * 64
first = dict(offer, provider="G2Bulk", catalog_family="topups", catalog_id="pubg-alpha",
             source_id="topup:" + "c" * 64, link_ref=a,
             topup_info={"fields": ["userid"], "notes": "Доступ зависит от региона."})
second = dict(first, catalog_id="pubg-beta", source_id="topup:" + "d" * 64, link_ref=b)
fallback = dict(first, catalog_id="<invalid>", source_id="", link_ref=None, title="90 UC", region=None)
reference = dict(first, catalog_id="pubg-reference", source_id="topup:" + "e" * 64,
                 link_ref=None, title="120 UC", region=None)
catalog = dict(shop="7", game="PUBG Mobile", item_scope="mock", groups=[],
               standalone_offers=[first, second], unmatched={"G2Bulk": [fallback, reference]}, stats={"G2Bulk": stats})


def check(browser, width, height, theme):
    page = browser.new_page(viewport=dict(width=width, height=height), is_mobile=True, has_touch=True)
    page.set_default_timeout(5000)
    errors, writes, route_changes = [], [], []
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
            writes.append(url.path)
        if url.path == "/api/plugins/comparison/item" and "routes" in r.request.post_data_json:
            route_changes.append(r.request.post_data_json["routes"])
        responses = {
            "/api/bootstrap": {"dashboard": {"connections": [{"id": 7, "active": True}]}},
            "/api/plugins": {"plugins": [], "partner_management": {"shop": "7", "rows": []}},
            "/api/plugins/comparison": catalog,
            "/api/plugins/comparison/refresh": {"shop": "7", "game": "PUBG Mobile", "results": []},
            "/api/items/cached-search": {"connection_id": "7", "items": [{"id": "p42", "name": "60 UC"}]},
            "/api/plugins/comparison/item": dict(item_id="p42", scope="mock", version="mock-42", price=150,
                                               title="60 UC", status="APPROVED", commission=10, withdrawal=0,
                                               observed=offer["cache_loaded_at"], routes=route_changes[-1] if route_changes else []),
        }
        if url.path in responses:
            return r.fulfill(json=responses[url.path])
        return r.fulfill(status=404, json={})

    page.route("**/*", route)
    page.add_init_script("window.Telegram={WebApp:{initData:'mock'}}")
    page.goto("http://local.test/")
    page.evaluate("theme => document.documentElement.dataset.theme = theme", theme)
    page.click(".nav-item[data-view=plugins]")
    result = page.locator("#provider-comparison-result")
    page.fill("#provider-comparison-filter", "pubg-beta")
    page.press("#provider-comparison-filter", "Enter")
    result.get_by_text("Код игры: pubg-beta", exact=True).wait_for()
    assert "pubg-alpha" not in result.inner_text()
    page.fill("#provider-comparison-filter", "pubg-reference")
    page.press("#provider-comparison-filter", "Enter")
    result.get_by_text("Код игры: pubg-reference", exact=True).wait_for()
    assert "pubg-beta" not in result.inner_text()
    page.fill("#provider-comparison-filter", "")
    page.press("#provider-comparison-filter", "Enter")
    result.get_by_text("Справочные цены без пары", exact=True).click()
    result.get_by_text("Код игры не подтверждён", exact=True).wait_for()
    assert "topup:" not in result.text_content() and "<invalid>" not in result.text_content()
    assert "Доступ зависит от региона." in result.inner_text()
    panel = page.locator("#supplier-item-panel")
    panel.locator(":scope > details > summary").click()
    panel.locator("input").fill("60 UC")
    panel.locator("[data-search]").click()
    panel.locator("[data-item='0']").click()
    select = panel.locator("select")
    select.wait_for()
    options = select.locator("option").all_text_contents()
    assert any("pubg-alpha" in text and "60 UC" in text for text in options)
    assert any("pubg-beta" in text and "60 UC" in text for text in options)
    assert all("topup:" not in text for text in options)
    select.select_option(label=next(text for text in options if "pubg-beta" in text))
    panel.locator("[data-link]").click()
    assert not route_changes
    linked = panel.locator(".workflow-step:not([role])")
    assert "Код игры: pubg-beta" in linked.inner_text()
    linked.locator("[data-route]").click()
    panel.get_by_text("Маршруты для расчёта сохранены.", exact=True).wait_for()
    assert route_changes == [[b]]
    assert "Код игры: pubg-beta" in panel.locator(".workflow-step[role=status]").inner_text()
    assert "topup:" not in panel.text_content()
    assert page.evaluate('JSON.parse(localStorage.getItem("pa.supplierLinks.v1.mock-42.PUBG Mobile"))') == [b]
    assert set(writes) <= {"/api/plugins/comparison/item", "/api/plugins/comparison/refresh"}
    assert page.evaluate("document.documentElement.scrollWidth") == width
    assert not errors, errors
    page.close()


if __name__ == "__main__":
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw, pw.chromium.launch(executable_path=os.environ["CHROMIUM"]) as browser:
        for size in ((360, 800), (390, 844)):
            for theme in ("dark", "light"):
                check(browser, *size, theme)
                print(*size, theme, "OK")
