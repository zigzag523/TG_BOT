"""Mock-only mobile regression. Run python -m tools.procurement_webview_smoke with CHROMIUM set."""
import json
import os
import re
import sys
import time
from urllib.parse import urlsplit
from uuid import UUID

from tests.test_miniapp_server import signed_init_data
from tools.procurement_test_ui_smoke import DEMO, STATIC, fixture


def check(browser, width, height, theme, unavailable=False, capability_status=200, capability_shop=7, partial=False):
    page = browser.new_page(viewport={"width": width, "height": height}, is_mobile=True,
                            has_touch=True, reduced_motion="reduce")
    page.set_default_timeout(5000)
    errors, requests, events = [], [], []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("dialog", lambda dialog: dialog.accept())
    auth = signed_init_data() if unavailable else "mock"
    page.add_init_script("""
        window.Telegram = {WebApp: {initData: """ + json.dumps(auth) + """}};
        Object.defineProperty(window.crypto, "randomUUID", {value: undefined, configurable: true});
    """)
    item = fixture("item-001")
    case_requests = []
    saved_rule = dict(routes=item["routes"], net_bps=8000, max_minor=110,
                      daily_minor=500, daily_count=3, fallback="STOP")
    catalog_items = [dict(item, routes=[], offers=[])]
    if partial:
        catalog_items.append(fixture("item-002"))
    deal_id = "auto-demo-37c2638a-71ec-4446-987a-20bfd91296cd"
    order = dict(provider="Demo-B", item_id=item["item_id"], deal_id=deal_id, result="UNKNOWN",
                 total=100, created_at=1735732800)

    def route(r):
        nonlocal saved_rule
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
            return r.fulfill(json={"shop": "7", "game": "PUBG Mobile"})
        if path == "/api/shared-catalog/prices":
            return r.fulfill(json={"mock": True, "items": []})
        data = dict(DEMO, connection_id=7)
        name = path.rsplit("/", 1)[-1]
        body = r.request.post_data_json if r.request.method == "POST" else {}
        if unavailable and ("/auto/" in path or name in ("preview", "execute")):
            case_requests.append((r.request.method, name, body))
            assert r.request.headers["authorization"] == "tma " + auth
            if name == "capabilities":
                if capability_status != 200:
                    return r.fulfill(status=capability_status, json={})
                return r.fulfill(json=dict(
                    DEMO, connection_id=capability_shop, available=partial,
                    items=catalog_items,
                    balance=dict(available=900, held=100, spent=0, loss=0)))
            if name == "preview":
                data.update(**body, recommended=None, alternatives=[], checked=0, can_submit=False,
                            message="Полная цена или наличие не подтверждены.")
            elif name == "balance":
                data["balance"] = dict(available=900, held=100, spent=0, loss=0)
            elif name == "rule":
                if r.request.method == "POST":
                    assert body == {"connection_id": 7, "item_id": "item-001", "enabled": False}
                    saved_rule = None
                    data["rule"] = None
                else:
                    data["rule"] = saved_rule if "item_id=item-001" in url.query else None
            elif name == "history":
                data["orders"] = [order]
            elif name == "reconcile":
                data.update(deal_id=deal_id, status="UNKNOWN")
            else:
                return r.fulfill(status=400, json={})
            return r.fulfill(json=data)
        if "/auto/" in path:
            if name in ("balance", "capabilities"):
                data.update(available=True, items=[item], balance=dict(available=900, held=100, spent=0))
            elif name == "rule":
                data.update(rule=dict(routes=item["routes"], net_bps=8000, max_minor=110,
                                      daily_minor=500, daily_count=3, fallback="STOP"))
            elif name == "paid":
                events.append(body["event_id"])
                if len(events) == 1:
                    return r.abort()
                data.update(status="duplicate")
            elif name == "history":
                data.update(orders=[order])
        elif name == "history":
            data.update(orders=[dict(provider="Demo-B", product="demo-60", state="UNKNOWN", total=100,
                                     request_id=requests[0][1], timestamp=1735732800)])
        elif name == "preview":
            best = dict(item["offers"][1], expires_at=int(time.time()) + 120)
            data.update(**body, recommended=best, alternatives=[item["offers"][0]], checked=2,
                        can_submit=True, version="1" * 64, message="Минимальная полная цена.")
        elif name in ("execute", "status"):
            requests.append((name, body["request_id"]))
            data.update(request_id=body["request_id"], state="UNKNOWN", total=100)
        else:
            return r.fulfill(status=404, json={})
        return r.fulfill(json=data)

    page.route("**/*", route)
    page.goto("https://test.local/")
    page.evaluate("theme => document.documentElement.dataset.theme = theme", theme)
    if unavailable:
        with page.expect_response("**/api/procurement/mock/auto/capabilities"):
            page.click(".nav-item[data-view=plugins]")
    else:
        page.click(".nav-item[data-view=plugins]")
    page.click("#procurement-test > summary")
    if unavailable:
        if capability_status != 200 or capability_shop != 7:
            page.fill("[name=ceiling]", "110")
            page.click("[data-manual] form button")
            page.locator("[data-quote]").get_by_text("Полная цена или наличие не подтверждены.", exact=True).wait_for()
            assert page.locator("[data-auto]").is_hidden()
            page.click("#supplier-tab-orders")
            assert page.locator("#auto-test-orders").is_hidden()
            assert not errors, errors
            assert not any(name == "history" or name == "reconcile" for _, name, _ in case_requests)
            page.close()
            return
        page.click("[data-auto] > summary")
        assert "в резерве 100 TEST" in page.locator("[data-auto] [data-balance]").inner_text()
        picker = page.locator("[data-auto] [data-item]")
        picker.select_option(label="Демо · 60 единиц · item-001 · нет предложений")
        disable = page.locator("[data-auto] [data-disable]")
        disable.wait_for()
        assert not page.locator("[data-auto] form, [data-auto] [data-paid]").count()
        assert not any(method == "POST" for method, _, _ in case_requests)
        disable.click()
        page.locator("[data-rule]").get_by_text("Правило TEST выключено", exact=True).wait_for()
        assert not disable.count()
        assert not page.locator("[data-auto] form, [data-auto] [data-paid]").count()
        if partial:
            picker.select_option(label="Демо · 120 единиц · item-002")
            page.locator("[data-auto] form").wait_for()
        page.fill("[name=ceiling]", "110")
        page.click("[data-manual] form button")
        page.locator("[data-quote]").get_by_text("Полная цена или наличие не подтверждены.", exact=True).wait_for()
        assert not page.locator("[data-quote] button").count()
        page.click("#supplier-tab-orders")
        page.click("#auto-test-orders > summary")
        orders = page.locator("#auto-test-orders")
        orders.get_by_text("Демо · 60 единиц · 100 TEST", exact=True).wait_for()
        orders.get_by_text("Резерв сохраняется до сверки.", exact=False).wait_for()
        page.get_by_role("button", name="Сверить автозаказ TEST").click()
        orders.get_by_text("Сумма TEST в резерве до сверки.", exact=True).wait_for()
        assert [(name, body) for method, name, body in case_requests if method == "POST" and name != "preview"] == [
            ("rule", {"connection_id": 7, "item_id": "item-001", "enabled": False}),
            ("reconcile", {"connection_id": 7, "deal_id": deal_id}),
        ]
        assert not errors, errors
        page.close()
        print(f"Withdrawn offers (partial={partial}): disable, balance, history and reconcile OK")
        return
    page.fill("[name=ceiling]", "110")
    page.click("[data-manual] form button")
    confirm = page.locator("[data-quote] button")
    confirm.wait_for()
    page.wait_for_function("""() => document.querySelector('[data-quote] button').getBoundingClientRect().bottom
        < document.querySelector('.bottom-nav').getBoundingClientRect().top""")
    assert "лимит 110 TEST" in page.locator("[data-quote]").inner_text()
    confirm.click()
    page.locator("[data-manual-state]").get_by_text("Сумма TEST в резерве", exact=False).wait_for()
    page.click("[data-manual-state] button")
    page.locator("[data-manual-state] [role=status]").get_by_text("Нужна сверка", exact=False).wait_for()
    page.click("[data-manual] form button")
    page.locator("[data-quote] strong").first.wait_for()
    assert not confirm.count()
    request_id = requests[0][1]
    assert re.fullmatch("[0-9a-f]{32}", request_id)
    assert requests == [("execute", request_id), ("status", request_id)]
    page.click("[data-auto] > summary")
    page.wait_for_selector("[data-paid]")
    assert page.locator("[data-setup]").is_hidden()
    assert page.locator("[data-rule] label:has(input[type=checkbox])").evaluate_all(
        "els => els.length === 3 && els.every(el => el.offsetHeight >= 44 && el.offsetWidth >= 44)")
    page.click("[data-paid]")
    page.get_by_text("Не удалось подтвердить действие TEST.", exact=False).wait_for()
    page.click("[data-paid]")
    page.get_by_text("Событие уже обработано", exact=True).wait_for()
    assert len(events) == 2 and events[0] == events[1] == str(UUID(events[0]))
    page.click("#supplier-tab-orders")
    page.click("#manual-test-orders > summary")
    page.wait_for_selector("#manual-test-orders article")
    page.click("#auto-test-orders > summary")
    page.locator("#auto-test-orders").get_by_text("Демо · 60 единиц · 100 TEST", exact=True).wait_for()
    assert "2025" in page.locator("[data-auto-history]").inner_text()
    page.wait_for_function("""() => document.querySelector('[data-auto-history] button').getBoundingClientRect().bottom
        < document.querySelector('.bottom-nav').getBoundingClientRect().top""")
    assert page.evaluate("document.documentElement.scrollWidth") == width
    assert not errors, errors
    if folder := os.getenv("PROCUREMENT_SCREENSHOTS_DIR"):
        page.screenshot(path=f"{folder}/{width}-{theme}-orders.png")
    page.close()
    print(width, height, theme, "OK")


if __name__ == "__main__":
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        chromium = pw.chromium.launch(executable_path=os.getenv("CHROMIUM", "/usr/bin/chromium"))
        if "--no-offers" in sys.argv:
            for partial in (False, True):
                check(chromium, 360, 800, "dark", unavailable=True, partial=partial)
            for status, shop in ((403, 7), (404, 7), (200, 8)):
                check(chromium, 360, 800, "dark", unavailable=True, capability_status=status, capability_shop=shop)
            print("Forbidden, missing and wrong-shop capabilities remain hidden")
        else:
            for size in ((360, 800), (390, 844)):
                for color in ("dark", "light"):
                    check(chromium, *size, color)
        chromium.close()
