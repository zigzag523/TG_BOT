"""Run with CHROMIUM pointing at a local Chromium executable."""
import os
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

STATIC = Path("bot/miniapp/static")


def check(browser, width, height, theme):
    page = browser.new_page(viewport={"width": width, "height": height}, is_mobile=True, has_touch=True)
    page.set_default_timeout(5000)
    gifts, errors = [], []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.add_init_script('window.Telegram = {WebApp: {initData: "mock"}}')
    game = {"appid": 42, "name": "Демо-игра " + "X" * 60, "available": None}

    def route(r):
        url = urlsplit(r.request.url)
        if url.hostname != "test.local":
            return r.abort()
        path = url.path
        if path == "/":
            return r.fulfill(path=STATIC / "index.html")
        if path.startswith("/static/"):
            return r.fulfill(path=STATIC / path[8:])
        if path == "/api/bootstrap":
            return r.fulfill(json={"dashboard": {"connections": [{"id": 7, "active": True}]}})
        if path == "/api/plugins":
            return r.fulfill(json={"plugins": [], "partner_management": {"shop": "7", "rows": []}})
        if path == "/api/plugins/comparison":
            return r.fulfill(json={"shop": "7", "game": "PUBG Mobile"})
        if not ("/steam-gifts" in path or "/steam-keys" in path):
            return r.fulfill(status=404, json={})
        params = parse_qs(url.query)
        gifts.append((r.request.method, path, params))
        steamru = "/steamru/" in path
        keys = "/steam-keys" in path
        source = dict(provider="steamru", family="keys" if keys else "gifts") if steamru else {}
        assert r.request.headers["authorization"] == "tma mock"
        assert params.get("shop") == (["7"] if steamru else None)
        if params.get("search") == ["error"]:
            return r.fulfill(status=429, json={})
        if path.endswith("/42"):
            if keys:
                return r.fulfill(json=dict(**source, game=game, currency="USD", orderable=False, prices_checked_at=None,
                    variants=[dict(option_id=7, name="DLC", content_kind="dlc", platform="steam", region="GLOBAL",
                        countries=["KG", "KZ"], excluded_countries=["KZ"], indicative_price="8.5", stock=0, min_quantity=1, max_quantity=0)]))
            return r.fulfill(json=dict(**source, game=game, currency="USD", orderable=False,
                prices_checked_at=None, fetched_at="2026-01-01T12:00:00Z",
                editions=[dict(name="Deluxe", edition_id="edition-1", regions=[
                    dict(region="CIS", countries=["KG", "KZ"], indicative_price="9.889")])]))
        return r.fulfill(json=dict(**source, games=[game], page=int(params["page"][0]), has_more=params["page"] == ["1"]))

    page.route("**/*", route)
    page.goto("https://test.local/")
    page.evaluate("theme => document.documentElement.dataset.theme = theme", theme)
    page.click(".nav-item[data-view=plugins]")
    host = page.locator("#steam-gifts")
    assert not host.locator("form").is_visible()
    host.locator("summary").click()
    assert not gifts
    host.locator("[name=query]").fill("Demo")
    host.locator("form button").click()
    host.locator("[data-game]").wait_for()
    host.locator("[data-next]").click()
    host.get_by_text("Страница 2", exact=False).wait_for()
    host.locator("[name=provider]").select_option("steamru")
    assert not host.locator("[data-game]").count()
    assert len(gifts) == 2
    host.locator("form button").click()
    host.locator("[data-game]").click()
    host.get_by_text("CIS · KG, KZ", exact=True).wait_for()
    assert "9.889 USD" in host.inner_text()
    assert "Проверка цены у поставщика: неизвестно" in host.inner_text()
    assert "Наличие неизвестно" in host.inner_text()
    host.locator("[name=provider]").select_option("steamru-keys")
    assert not host.locator("[data-game]").count()
    host.locator("form button").click()
    host.locator("[data-game]").click()
    host.get_by_text("Исключения: KZ", exact=True).wait_for()
    assert "Дополнение (DLC)" in host.inner_text() and "8.5 USD" in host.inner_text() and "Остаток по API: 0" in host.inner_text()
    host.locator("[name=query]").fill("error")
    host.locator("form button").click()
    host.get_by_text("Слишком много запросов.", exact=False).wait_for()
    assert host.locator("[name=query]").input_value() == "error"
    assert not host.locator("[data-game]").count()
    assert len(gifts) == 7 and all(method == "GET" for method, _, _ in gifts)
    assert page.evaluate("document.documentElement.scrollWidth") == width
    assert not errors, errors
    page.close()


if __name__ == "__main__":
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw, pw.chromium.launch(executable_path=os.getenv("CHROMIUM", "/usr/bin/chromium")) as browser:
        for width, height in ((360, 800), (390, 844)):
            for theme in ("dark", "light"):
                check(browser, width, height, theme)
                print(width, height, theme, "OK")
