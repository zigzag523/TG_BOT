"""Chromium smoke for TEST flows using the normal Mini App entry point and stubbed HTTP."""
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit


from modules.procurement_preview import PRODUCTS, catalog_offers
from playerok.mock_auto import fixture as item_fixture

STATIC = Path("bot/miniapp/static")
DEMO = {"demo": True, "currency": "TEST"}


def fixture(item):
    # The registry publishes routes explicitly. An empty snapshot means withdrawal.
    published = {"mock-a": (120, 1), "mock-b": (100, 1)}
    now = int(datetime.now(timezone.utc).timestamp())
    offers = [row for name in PRODUCTS for row in catalog_offers(name, now, published)]
    return item_fixture(item, offers)


def smoke(browser, width, theme, mode):
    page = browser.new_page(viewport={"width": width, "height": 800})
    page.set_default_timeout(5000)
    page.on("dialog", lambda dialog: dialog.accept())
    errors, writes, manual, auto = [], [], {}, {}
    rule = None
    paid_event = None
    balance = dict(available=0, held=0, spent=0, loss=0)
    page.on("pageerror", lambda error: errors.append(str(error)))
    expiry = int(datetime.now(timezone.utc).timestamp()) + 60

    def route(r):
        nonlocal rule, paid_event
        url = urlsplit(r.request.url)
        path = url.path
        if url.hostname != "test.local":
            return r.abort()
        if path == "/":
            return r.fulfill(path=STATIC / "index.html")
        if path.startswith("/static/"):
            return r.fulfill(path=STATIC / path[8:])
        if path == "/api/bootstrap":
            return r.fulfill(json={"dashboard": {"connections": [{"active": True, "id": 7}]}})
        if path == "/api/plugins":
            return r.fulfill(json={"plugins": [], "partner_management": {"shop": "7", "rows": []}})
        if path == "/api/plugins/comparison":
            return r.fulfill(json={"shop": "7", "game": parse_qs(url.query)["game"][0]})
        if mode == "production":
            return r.fulfill(status=404, json={})
        if path == "/api/shared-catalog/prices":
            return r.fulfill(json={"mock": True, "items": [
                {"mock": True, "currency": "TEST", "source": "mock-a", "product": "demo-60", "price_minor": 99}]})
        body = r.request.post_data_json if r.request.method == "POST" else None
        if body is not None:
            assert not ({"token", "api_key", "api_secret"} & body.keys())
            writes.append((path, body))
        name = path.rsplit("/", 1)[-1]
        if "/auto/" in path:
            if mode == "preview":
                return r.fulfill(status=403, json={})
            data = {**DEMO, "connection_id": 7}
            if name in ("setup", "capabilities", "balance"):
                if name == "setup":
                    balance.update(available=1000)
                data.update(available=True, items=[fixture("item-001"), fixture("item-002")], balance=balance)
            elif name == "rule":
                if body is not None:
                    rule = body if body["enabled"] else None
                data.update(rule=rule)
            elif name == "paid":
                assert body["item_id"] == "item-001"
                assert body["connection_id"] == 7
                if paid_event is not None:
                    assert paid_event == body["event_id"]
                auto.update(deal_id="auto-demo-" + body["event_id"], item_id=body["item_id"],
                            total=100, provider="Demo-B", result="UNKNOWN")
                balance.update(available=900, held=100)
                data.update(deal_id=auto["deal_id"], status="duplicate" if paid_event else "UNKNOWN")
                if paid_event is None:
                    paid_event = body["event_id"]
                    return r.abort()
            elif name == "history":
                data.update(orders=[auto] if auto else [])
            elif name == "reconcile":
                assert body == {"connection_id": 7, "deal_id": auto["deal_id"]}
                auto.update(result="SUCCESS", delivered_at=expiry)
                balance.update(held=0, spent=100)
                data.update(deal_id=auto["deal_id"], status="delivered")
            return r.fulfill(json=data)
        if name == "preview":
            assert body == {"product": "demo-60", "ceiling": 110, "policy": "STOP"}
            row = dict(provider="Demo-B", base=90, fee=8, markup=2, total=100, expires_at=expiry)
            return r.fulfill(json={**DEMO, **body, "message": "Минимальная полная цена", "checked": 3,
                                   "version": "1" * 64, "recommended": row, "can_submit": mode == "test"})
        if name == "execute":
            assert body["confirm"] is True and body["version"] == "1" * 64
            assert re.fullmatch("[0-9a-f]{32}", body["request_id"])
            assert not manual
            manual.update(request_id=body["request_id"], state="UNKNOWN", product=body["product"],
                          total=100, provider="Demo-B", timestamp=expiry)
        elif name == "reconcile":
            assert body == {"request_id": manual["request_id"]}
            manual["state"] = "SUCCESS"
        elif name == "history":
            return r.fulfill(json={**DEMO, "orders": [manual] if manual else [], "next_cursor": None})
        return r.fulfill(json={**DEMO, **manual})

    def layout():
        assert page.evaluate("document.documentElement.scrollWidth") <= width
        assert not errors, errors

    page.route("**/*", route)
    page.add_init_script("window.Telegram={WebApp:{initData:'mock'}}")
    page.goto("https://test.local/")
    page.evaluate("theme => document.documentElement.dataset.theme = theme", theme)
    with page.expect_response("**/api/shared-catalog/prices"):
        page.click(".nav-item[data-view=plugins]")
    test = page.locator("#procurement-test")
    if mode == "production":
        assert test.is_hidden()
        page.click("#supplier-tab-orders")
        assert page.locator("#manual-test-orders").is_hidden()
        assert not writes
    else:
        test.locator(":scope > summary").click()
        shared = test.get_by_text("Общий каталог TEST", exact=True)
        shared.click()
        test.get_by_text("99 TEST", exact=True).wait_for()
        shared.click()
        test.locator("input[name=ceiling]").fill("110")
        test.get_by_text("Проверить цену TEST", exact=True).click()
        test.get_by_text("Demo-B · 100 TEST", exact=True).wait_for()
        layout()
        if os.getenv("PROCUREMENT_SCREENSHOTS"):
            page.screenshot(path=f"/tmp/procurement-test-{width}-{theme}.png")
        if mode == "preview":
            assert not test.get_by_text("Подтвердить закупку TEST").count()
            assert test.locator("[data-auto]").is_hidden()
        else:
            test.get_by_text("Подтвердить закупку TEST", exact=True).click()
            test.get_by_text("Нужна сверка · 100 TEST", exact=True).wait_for()
            test.get_by_text("Проверить цену TEST", exact=True).click()
            test.get_by_text("Demo-B · 100 TEST", exact=True).wait_for()
            assert not test.get_by_text("Подтвердить закупку TEST").count()
            page.click("#supplier-tab-orders")
            page.click("#manual-test-orders > summary")
            page.get_by_text("Сверить попытку TEST", exact=True).click()
            page.locator("#manual-test-orders").get_by_text("Demo-B · Подтверждён", exact=True).wait_for()
            page.click("#supplier-tab-compare")
            auto_panel = test.locator("[data-auto]")
            auto_panel.locator(":scope > summary").click()
            auto_panel.get_by_text("Открыть тестовый остаток", exact=True).click()
            auto_panel.get_by_text("Тестовый остаток открыт.", exact=True).wait_for()
            auto_panel.locator("input[name=route]").nth(1).check()
            for field, value in [("max_minor", "120"), ("daily_minor", "500"), ("daily_count", "2")]:
                auto_panel.locator(f"input[name={field}]").fill(value)
            auto_panel.locator("input[name=consent]").check()
            auto_panel.get_by_text("Сохранить правило TEST", exact=True).click()
            auto_panel.get_by_text("Создать тестовую оплату", exact=True).click()
            auto_panel.get_by_text("Не удалось подтвердить действие TEST.", exact=False).wait_for()
            auto_panel.get_by_text("Проверить то же событие TEST", exact=True).click()
            auto_panel.get_by_text("Событие уже обработано", exact=True).wait_for()
            layout()
            page.click("#supplier-tab-orders")
            auto_orders = page.locator("#auto-test-orders")
            auto_orders.locator(":scope > summary").click()
            auto_orders.get_by_text("Сверить автозаказ TEST", exact=True).click()
            auto_orders.get_by_text("Тестовая выдача записана", exact=True).wait_for()
            layout()
            page.click("#supplier-tab-compare")
            auto_panel.get_by_text("Выключить правило TEST", exact=True).click()
            auto_panel.get_by_text("Правило TEST выключено", exact=True).wait_for()
            assert [path.rsplit("/", 1)[-1] for path, _ in writes].count("execute") == 1
    layout()
    print(width, theme, mode, "OK")
    page.close()


if __name__ == "__main__":
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("CHROMIUM", "/usr/bin/chromium"))
        for width in (360, 390):
            for theme in ("dark", "light"):
                smoke(browser, width, theme, "test")
        smoke(browser, 360, "dark", "production")
        smoke(browser, 390, "light", "preview")
