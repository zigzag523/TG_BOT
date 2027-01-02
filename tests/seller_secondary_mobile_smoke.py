"""Offline Chromium smoke for the seller's secondary screens."""
import os
from pathlib import Path
from urllib.parse import urlsplit

FIXTURES = {
    "/api/bootstrap": {"user": {}, "dashboard": {
        "features": ["competitor_prices", "automation_repeat"],
        "active_connection_status": "active",
        "connections": [{"id": 7, "active": True, "status": "active"}],
    }},
    "/api/operations": {"snapshot_available": False},
    "/api/automations": {"items": []},
    "/api/automations/history": {"items": []},
    "/api/seller-tools/deadlines": {"items": []},
    "/api/competitors": {"items": []},
    "/api/competitors/recommendations": {"items": []},
    "/api/competitors/own-items": {"items": [{"id": "mine", "name": "Моя карточка"}]},
}


def smoke(browser, static, width, height, theme, shots):
    from playwright.sync_api import expect

    page = browser.new_page(viewport={"width": width, "height": height}, is_mobile=True,
                            has_touch=True, reduced_motion="reduce")
    page.set_default_timeout(4500)
    errors, writes, previews = [], [], []

    def route(intercept):
        request = intercept.request
        url = urlsplit(request.url)
        if url.hostname != "local.test":
            return intercept.abort()
        if request.method == "POST" and url.path == "/api/competitors/link/preview":
            previews.append(intercept)
            return
        if request.method != "GET":
            writes.append(url.path)
            return intercept.abort()
        if url.path == "/":
            return intercept.fulfill(path=static / "index.html")
        if url.path.startswith("/static/"):
            return intercept.fulfill(path=static / url.path[8:])
        return intercept.fulfill(json=FIXTURES.get(url.path, {}))

    def show(screen):
        page.tap("[data-more-toggle]")
        page.tap(f'.more-link[data-view="{screen}"]')

    def capture(screen, anchor):
        assert page.evaluate("document.documentElement.scrollWidth") <= width
        if shots:
            page.locator(anchor).evaluate("e => e.scrollIntoView({block:'center'})")
            page.screenshot(path=shots / f"{width}-{theme}-{screen}.png")

    def answer_preview(name):
        intercept = previews.pop()
        with page.expect_response(lambda response: response.url.endswith("/link/preview")):
            intercept.fulfill(json={"own": {"id": "mine", "name": "Моя карточка", "price": 120},
                                    "competitor": {"id": "rival", "name": name, "price": 100},
                                    "confirmation_token": "offline"})
        page.evaluate("new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")

    page.on("pageerror", lambda e: errors.append(str(e)))
    page.route("**/*", route)
    page.add_init_script("window.Telegram={WebApp:{initData:'mock'}}")
    page.goto("http://local.test/")
    if theme == "light":
        page.tap("#theme-toggle")
    expect(page.locator("html")).to_have_attribute("data-theme", theme)
    show("operations")
    page.tap("#control-summary")
    expect(page.locator("#control-center-state")).to_contain_text("Не удалось получить состояние")
    page.tap("#control-refresh")
    expect(page.locator("#control-center-state")).to_contain_text("Не удалось получить состояние")
    page.tap("#workflow-history-details summary")
    expect(page.locator("#workflow-history")).to_contain_text("Пока нет выполненных сценариев")
    capture("operations", "#control-summary")

    show("tools")
    page.tap("#deadlines-refresh")
    expect(page.locator("#deadlines-content")).to_contain_text("Нет активных оплаченных заказов")
    page.tap("#tools-advanced > summary")
    page.get_by_text("Возмещение расходов на продвижение", exact=True).tap()
    page.tap("#promo-review-calculate")
    expect(page.locator("#promo-review-result")).to_contain_text("Недостаточно проверенных сведений")
    page.locator("#promo-review-date").fill("2026-12-31")
    expect(page.locator("#promo-review-result")).to_be_empty()
    capture("tools", "#promo-review-date")

    show("competitors")
    expect(page.locator("#competitor-watch-list")).to_contain_text("Пока нет наблюдений")
    page.tap("#competitor-link-setup > summary")
    page.locator('[data-own-search="single"]').fill("Моя")
    page.tap('[data-search-own-item="single"]')
    own = page.locator('[data-own-item="single"]')
    expect(own.locator('option[value="mine"]')).to_have_count(1)
    page.tap('[data-own-item="single"] + button')
    page.locator(".studio-period-option").filter(has_text="Моя карточка").tap()
    ref = page.locator("#link-ref")
    ref.fill("rival")
    with page.expect_request(lambda request: request.url.endswith("/link/preview")):
        page.tap("#link-preview")
    answer_preview("Первая карточка")
    confirm = page.locator("#link-confirm")
    expect(confirm).to_be_visible()
    ref.fill("другая-карточка")
    expect(confirm).to_have_count(0)
    expect(page.locator("#link-result")).to_contain_text("Проверьте пару заново")
    capture("competitors", "#link-ref")
    with page.expect_request(lambda request: request.url.endswith("/link/preview")):
        page.tap("#link-preview")
    ref.fill("третья-карточка")
    answer_preview("Устаревший ответ")
    expect(confirm).to_have_count(0)
    with page.expect_request(lambda request: request.url.endswith("/link/preview")):
        page.tap("#link-preview")
    assert previews[0].request.post_data_json["competitor"] == "третья-карточка"
    answer_preview("Актуальная карточка")
    expect(confirm).to_be_visible()
    expect(page.locator("#link-result")).to_contain_text("Актуальная карточка")
    page.tap('[data-own-item="single"] + button')
    page.locator(".studio-period-option").filter(has_text="Выберите свой товар").tap()
    expect(confirm).to_have_count(0)
    assert not errors and not writes, (errors, writes)
    page.close()
    print(f"{width}×{height} {theme}: OK", flush=True)


if __name__ == "__main__":
    from playwright.sync_api import sync_playwright

    shots = Path(os.environ["AUDIT_SHOTS"]) if os.getenv("AUDIT_SHOTS") else None
    if shots:
        shots.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=os.environ["CHROMIUM"])
        for width, height in ((360, 800), (390, 844)):
            for theme in ("dark", "light"):
                smoke(browser, Path(__file__).resolve().parents[1] / "bot/miniapp/static",
                      width, height, theme, shots)
        browser.close()
