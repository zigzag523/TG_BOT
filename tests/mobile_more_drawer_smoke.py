"""Run with CHROMIUM pointing to a local Chromium. All app requests are mocked."""
import os
from pathlib import Path
from urllib.parse import urlsplit



def check(browser, width, height, wallet):
    from playwright.sync_api import expect
    static = Path(__file__).resolve().parents[1] / "bot/miniapp/static"
    page = browser.new_page(viewport={"width": width, "height": height},
                            is_mobile=True, has_touch=True, reduced_motion="reduce")
    page.set_default_timeout(4000)
    errors, writes = [], []

    def route(request):
        url = urlsplit(request.request.url)
        if url.hostname != "local.test":
            return request.abort()
        if request.request.method != "GET":
            writes.append(url.path)
            return request.abort()
        if url.path == "/":
            return request.fulfill(path=static / "index.html")
        if url.path.startswith("/static/"):
            return request.fulfill(path=static / url.path[8:])
        if url.path == "/api/bootstrap":
            return request.fulfill(json={"user": {}, "dashboard": {
                "wallet_history_available": wallet, "features": [], "connections": [],
            }})
        return request.fulfill(json={"items": [], "has_next": False})

    page.on("pageerror", lambda error: errors.append(str(error)))
    page.route("**/*", route)
    page.add_init_script("window.Telegram={WebApp:{initData:'mock'}}")
    page.goto("http://local.test/")
    page.wait_for_selector("#daily-shortcuts")
    if wallet:
        page.tap("#theme-toggle")
    toggle = page.locator("[data-more-toggle]")
    close = page.locator("[data-more-close]")
    menu = page.locator("#more-menu")
    backdrop = page.locator("#more-backdrop")
    bottom = page.locator(".bottom-nav button")
    body = page.locator("body")
    theme = page.locator("#theme-toggle")

    def opened():
        toggle.tap()
        expect(close).to_be_focused()
        expect(toggle).to_have_attribute("aria-expanded", "true")

    def closed():
        expect(menu).to_have_attribute("aria-hidden", "true")
        expect(toggle).to_have_attribute("aria-expanded", "false")
        expect(menu).to_be_hidden()
        expect(backdrop).to_be_hidden()
        assert body.evaluate("e => getComputedStyle(e).overflow") != "hidden"
        assert not theme.evaluate("e => Boolean(e.closest('[inert]'))")

    def shot(label):
        if os.getenv("SHOTS"):
            page.screenshot(path=Path(os.environ["SHOTS"]) / f"{width}-{label}.png")

    expect(bottom).to_have_count(5)
    opened()
    wallet_link = expect(menu.locator("[data-view=wallet]"))
    if wallet:
        wallet_link.to_be_visible()
    else:
        wallet_link.to_be_hidden()
    last = menu.locator("button:visible").last
    page.keyboard.press("Shift+Tab")
    expect(last).to_be_focused()
    page.keyboard.press("Tab")
    expect(close).to_be_focused()
    for _ in range(menu.locator("button:visible").count() + 1):
        page.keyboard.press("Tab")
        assert menu.evaluate("e => e.contains(document.activeElement)")
    theme.evaluate("e => e.focus()")
    assert menu.evaluate("e => e.contains(document.activeElement)")
    assert theme.evaluate("e => Boolean(e.closest('[inert]'))")
    assert theme.evaluate("""e => {
        const rect = e.getBoundingClientRect();
        return document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2)
          === document.getElementById("more-backdrop");
    }""")
    page.keyboard.press("Escape")
    closed()
    expect(toggle).to_be_focused()

    opened()
    shot("portrait-open")
    page.set_viewport_size({"width": 844, "height": 390})
    expect(toggle).to_be_hidden()
    closed()
    expect(page.locator('.sidebar-link[data-view=home]')).to_be_focused()
    page.mouse.move(810, 200)
    page.mouse.wheel(0, 200)
    page.wait_for_function("scrollY > 0")
    shot("landscape")
    page.set_viewport_size({"width": width, "height": height})
    closed()
    shot("portrait-return")

    opened()
    close.tap()
    closed()
    expect(toggle).to_be_focused()
    opened()
    backdrop.tap(position={"x": 12, "y": 12})
    closed()
    expect(toggle).to_be_focused()
    opened()
    menu.locator("[data-view=analytics]").tap()
    closed()
    expect(toggle).to_be_focused()
    expect(page.get_by_role("heading", name="Аналитика")).to_be_visible()
    expect(toggle).to_have_attribute("aria-current", "page")
    bottom.first.tap()
    expect(page.get_by_role("heading", name="Обзор магазина")).to_be_visible()
    assert page.evaluate("matchMedia('(prefers-reduced-motion: reduce)').matches")
    assert not errors and not writes, (errors, writes)
    page.close()


if __name__ == "__main__":
    from playwright.sync_api import sync_playwright
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=os.environ["CHROMIUM"])
        for width, height, wallet in ((360, 800, False), (390, 844, True)):
            check(browser, width, height, wallet)
            print(f"{width}×{height}: OK", flush=True)
        browser.close()
