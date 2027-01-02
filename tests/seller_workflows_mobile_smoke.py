"""Optional local browser regression for catalog selection and CRM tabs."""
import os
from pathlib import Path
from urllib.parse import urlsplit

STATIC = Path(__file__).resolve().parents[1] / "bot/miniapp/static"
FIXTURES = {
    "/api/bootstrap": {"user": {}, "dashboard": {
        "features": ["bulk_manage", "profit", "auto_delivery", "new_messages", "new_sales"],
        "active_connection_status": "active",
        "connections": [{"active": True, "status": "active", "id": 7}],
    }},
    "/api/items": {"items": [{"id": "one", "name": "Тестовая карточка", "price": 120,
                             "status": "APPROVED"}], "page": 1, "total": 1},
    "/api/delivery": {"connection_id": 7, "templates": []},
    "/api/chats": {"items": [], "unread_chats": 0},
    "/api/buyers": {"items": [], "total": 0},
}


def check(browser, width, height, theme, shots=None):
    from playwright.sync_api import expect

    page = browser.new_page(viewport={"width": width, "height": height}, has_touch=True,
                            is_mobile=True, reduced_motion="reduce")
    page.set_default_timeout(4500)
    unexpected = []

    def route(intercept):
        request = intercept.request
        url = urlsplit(request.url)
        if url.hostname != "local.test":
            return intercept.abort()
        if request.method != "GET":
            unexpected.append(request.method + " " + url.path)
            return intercept.abort()
        if url.path == "/":
            return intercept.fulfill(path=STATIC / "index.html")
        if url.path.startswith("/static/"):
            return intercept.fulfill(path=STATIC / url.path[8:])
        return intercept.fulfill(json=FIXTURES.get(url.path, {}))

    def show(screen):
        page.tap(f'.nav-item[data-view="{screen}"]')

    def capture(name, anchor):
        assert page.evaluate("document.documentElement.scrollWidth") <= width
        if shots:
            page.locator(anchor).evaluate("e => e.scrollIntoView({block:'center'})")
            page.screenshot(path=shots / f"{width}-{theme}-{name}.png")

    page.on("pageerror", lambda error: unexpected.append(str(error)))
    page.route("**/*", route)
    page.add_init_script("window.Telegram={WebApp:{initData:'mock'}}")
    page.goto("http://local.test/")
    if theme == "light":
        page.tap("#theme-toggle")
    expect(page.locator("html")).to_have_attribute("data-theme", theme)

    show("items")
    select = page.locator("[data-select-item=one]")
    page.tap(".product-card > details > summary")
    page.tap(".product-card .item-organizer > summary")
    page.locator("[data-org-note]").fill("Черновик заметки")
    page.tap(".studio-bulk-menu > summary")
    page.locator(".studio-bulk-details summary").filter(has_text="Массовое управление").tap()
    page.locator("#bulk-value").fill("125")
    select.press("Space")
    expect(select).to_be_checked()
    capture("items", "[data-select-item=one]")
    expect(select).to_be_focused()
    expect(page.locator("[data-org-note]")).to_have_value("Черновик заметки")
    expect(page.locator("#bulk-value")).to_have_value("125")
    expect(page.locator("#bulk-preview")).to_be_enabled()
    select.press("Space")
    expect(select).to_be_focused()
    expect(page.locator("#bulk-preview")).to_be_disabled()

    show("delivery")
    expect(page.locator("#delivery-template-setup")).to_have_attribute("open", "")
    page.locator("#delivery-item-id").fill("demo-item")
    page.locator("#delivery-payload").fill("Тестовый черновик инструкции")
    page.tap("#delivery-refresh")
    expect(page.locator("#delivery-templates")).to_contain_text("Шаблонов пока нет")
    expect(page.locator("#delivery-payload")).to_have_value("Тестовый черновик инструкции")
    capture("delivery", "#delivery-template-setup")

    show("crm")
    expect(page.locator("#crm-content")).to_contain_text("Playerok не вернул чаты")
    expect(page.locator("#crm-autoreply-tab")).to_be_disabled()
    buyers = page.locator("#crm-buyers-tab")
    buyers.press("Enter")
    page.wait_for_selector("#buyer-search")
    capture("crm", "#crm-buyers-tab")
    expect(buyers).to_be_focused()
    expect(buyers).to_have_attribute("aria-pressed", "true")
    expect(page.locator("#crm-chats-tab")).to_have_attribute("aria-pressed", "false")
    assert not unexpected, unexpected
    page.close()
    print(f"{width}×{height} {theme}: OK", flush=True)


if __name__ == "__main__":
    from playwright.sync_api import sync_playwright

    shots = Path(os.environ["AUDIT_SHOTS"]) if os.getenv("AUDIT_SHOTS") else None
    if shots:
        shots.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=os.environ["CHROMIUM"])
        for width, height in [(360, 800), (390, 844)]:
            for theme in ["dark", "light"]:
                check(browser, width, height, theme, shots)
        browser.close()
