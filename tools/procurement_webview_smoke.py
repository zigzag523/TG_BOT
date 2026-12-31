"""Mock-only mobile regression. Run python -m tools.procurement_webview_smoke with CHROMIUM set."""
import os
import re
import time
from urllib.parse import urlsplit
from uuid import UUID

from tools.procurement_test_ui_smoke import DEMO, STATIC, fixture


def check(browser, width, height, theme):
    page = browser.new_page(viewport={"width": width, "height": height}, is_mobile=True,
                            has_touch=True, reduced_motion="reduce")
    page.set_default_timeout(5000)
    errors, requests, events = [], [], []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("dialog", lambda dialog: dialog.accept())
    page.add_init_script("""
        window.Telegram = {WebApp: {initData: "mock"}};
        Object.defineProperty(window.crypto, "randomUUID", {value: undefined, configurable: true});
    """)
    item = fixture("item-001")
    order = dict(provider="Demo-B", item_id=item["item_id"], deal_id="demo", result="UNKNOWN",
                 total=100, created_at=1735732800)

    def route(r):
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
    page.click(".nav-item[data-view=plugins]")
    page.click("#procurement-test > summary")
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
        for size in ((360, 800), (390, 844)):
            for color in ("dark", "light"):
                check(chromium, *size, color)
        chromium.close()
