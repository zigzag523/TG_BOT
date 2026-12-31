"""Optional browser regression. Run with CHROMIUM=/path/to/chromium and Playwright."""
import os
import unittest
from pathlib import Path
from urllib.parse import urlsplit

STATIC = Path(__file__).resolve().parents[1] / "bot/miniapp/static"


@unittest.skipUnless(os.getenv("CHROMIUM"), "Set CHROMIUM for the local browser test")
class SellerMobileFeedback(unittest.TestCase):
    def test_seller_controls(self):
        from playwright.sync_api import expect, sync_playwright

        reads, writes, errors = [], [], []
        account = {}
        fixtures = {
            "/api/bootstrap": {"user": {}, "dashboard": {
                "wallet_history_available": True, "active_connection_status": "active",
                "connections": [{"id": 7, "active": True, "status": "active"}],
            }},
            "/api/seller/transactions": {"items": [
                {"id": 1, "direction": "IN", "operation": "SELL", "value": 15},
                {"id": 2, "direction": "OUT", "operation": "BUY", "value": 10},
            ], "has_next": False},
            "/api/finance": {"sales": {"confirmed_count": 1, "revenue": 15}},
            "/api/seller/account": {"account": account},
        }

        def handle(route):
            url = urlsplit(route.request.url)
            if url.hostname != "local.test":
                return route.abort()
            if route.request.method != "GET":
                writes.append(url.path)
                return route.abort()
            if url.path == "/":
                return route.fulfill(path=STATIC / "index.html")
            if url.path.startswith("/static/"):
                return route.fulfill(path=STATIC / url.path[8:])
            if url.path == "/api/finance":
                reads.append(url.query)
                if url.query == "days=7" and reads.count(url.query) == 1:
                    return route.fulfill(status=503, json={"message": "Нет ответа"})
                if url.query == "days=90":
                    return route.fulfill(status=403, json={"message": "Нет доступа"})
            return route.fulfill(json=fixtures.get(url.path, {}))

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=os.environ["CHROMIUM"])
            page = browser.new_page(viewport={"width": 360, "height": 800}, has_touch=True, is_mobile=True)
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.route("**/*", handle)
            page.add_init_script("window.Telegram={WebApp:{initData:'mock'}}")
            page.goto("http://local.test/")
            page.wait_for_selector("#daily-shortcuts")

            def open_screen(screen):
                page.tap("[data-more-toggle]")
                page.tap(f".more-link[data-view={screen}]")

            open_screen("analytics")
            page.wait_for_selector(".finance-headline")
            page.tap("#finance-period + button")
            page.get_by_role("button", name="7 дней", exact=True).tap()
            expect(page.locator("#finance-content [role=alert]")).to_have_text("Нет ответа")
            page.get_by_role("button", name="Повторить загрузку сводки").tap()
            page.wait_for_selector(".finance-headline")
            self.assertEqual(reads, ["days=30", "days=7", "days=7"])
            page.tap("#finance-period + button")
            page.get_by_role("button", name="90 дней", exact=True).tap()
            expect(page.locator("#finance-content [role=alert]")).to_have_text("Нет доступа")
            expect(page.locator("[data-finance-retry]")).to_have_count(0)

            open_screen("wallet")
            page.wait_for_selector(".wallet-transaction")
            for selector in ('[data-wallet-days="7"]', '[data-wallet-filter="out"]', '[data-wallet-days="0"]'):
                button = page.locator(selector)
                button.press("Enter")
                expect(button).to_be_focused()
                expect(button).to_have_attribute("aria-pressed", "true")
            expect(page.locator(".wallet-transaction")).to_have_count(1)

            open_screen("account")
            tags = page.locator("#seller-account-state .tag")
            expect(tags).to_have_count(5)
            expect(page.locator("#seller-account-state .tag:is(.good,.warn,.bad)")).to_have_count(0)
            account.update(is_blocked=False, has_frozen_balance=True, can_publish_items=False)
            page.tap("#seller-account-refresh")
            for index, tone in enumerate(("good", "warn", "bad")):
                expect(tags.nth(index)).to_have_class(f"tag {tone}")
            self.assertEqual(writes, [])
            self.assertEqual(errors, [])
            browser.close()


if __name__ == "__main__":
    unittest.main()
