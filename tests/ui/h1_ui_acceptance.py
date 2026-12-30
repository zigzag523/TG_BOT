"""H1 independent UI acceptance for Mini App (issue #43).

Runs the real frontend from this checkout against tests.ui.h1_mock_server
(synthetic data, fake service).  No production code or real Telegram/Playerok
credentials are used.

Example:
    python -m tests.ui.h1_ui_acceptance --spawn-server \\
        --out docs/audits/2026-12-30-h1-ui-acceptance

Requires the ``playwright`` Python package and a Chromium binary.  Set
``PLAYWRIGHT_CHROMIUM_EXECUTABLE`` if the packaged browser is not installed.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import socket
import struct
import subprocess
import sys
import time
import urllib.request
import zlib
from pathlib import Path

from playwright.sync_api import sync_playwright

H1_TOKEN = "123456789:unit-test-token-not-real"  # short synthetic token shared with the mock server (not a secret)
BASE_DEFAULT = "http://127.0.0.1:8765"
CHROME_CANDIDATES = [
    os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE"),
    "/opt/hermes/tools/chromium-1254/chrome-linux64/chrome",
    "/opt/hermes/tools/chromium-1260/chrome-linux64/chrome",
]


def signed_init_data(user_id: int = 777) -> str:
    import hashlib
    import hmac
    import time as _time
    from urllib.parse import urlencode

    fields = {
        "auth_date": str(int(_time.time())),
        "user": json.dumps({"id": user_id, "first_name": "H1 Synthetic", "username": "h1_seller"},
                           separators=(",", ":")),
    }
    check = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", H1_TOKEN.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


def solid_png() -> bytes:
    width, height = 96, 96
    row = b"\x00" + bytes([48, 108, 190]) * width
    raw = row * height

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw))
            + chunk(b"IEND", b""))


def port_open(port: int) -> bool:
    with socket.socket() as sock:
        sock.settimeout(0.5)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def control(base: str, scenario: str) -> None:
    req = urllib.request.Request(f"{base}/__h1/control", method="POST",
                                 data=json.dumps({"scenario": scenario}).encode(),
                                 headers={"Content-Type": "application/json"})
    urllib.request.urlopen(req, timeout=10).read()


def reset_backend(base: str) -> None:
    req = urllib.request.Request(f"{base}/__h1/reset", method="POST", data=b"{}",
                                 headers={"Content-Type": "application/json"})
    urllib.request.urlopen(req, timeout=10).read()


class Results:
    def __init__(self, out: Path):
        self.out = out
        self.rows: list[dict] = []

    def add(self, combo: str, scenario: str, status: str, detail: str, **extra) -> None:
        row = {"viewport_theme": combo, "scenario": scenario, "status": status, "detail": detail}
        row.update(extra)
        self.rows.append(row)
        print(f"[{status}] {combo} :: {scenario} :: {detail[:180]}", flush=True)

    def save(self) -> None:
        self.out.mkdir(parents=True, exist_ok=True)
        (self.out / "results.json").write_text(json.dumps(self.rows, ensure_ascii=False, indent=2),
                                               encoding="utf-8")


INIT_SCRIPT_TEMPLATE = r"""
(() => {
  const INIT_DATA = %s;
  const THEME = %s;
  try { localStorage.setItem("pa.miniapp.theme", THEME); } catch (_) {}
  const colors = [];
  const noop = () => {};
  const webApp = {
    initData: INIT_DATA,
    initDataUnsafe: {},
    colorScheme: THEME,
    platform: "android",
    version: "8.0",
    viewportStableHeight: window.innerHeight || 800,
    ready: noop, expand: noop, onEvent: noop,
    isVersionAtLeast: () => true,
    setHeaderColor: (c) => colors.push(["header", c]),
    setBackgroundColor: (c) => colors.push(["background", c]),
    setBottomBarColor: (c) => colors.push(["bottom", c]),
    openLink: noop, downloadFile: noop,
  };
  window.Telegram = { WebApp: webApp };
  window.__h1 = { colors, longTasks: [], cls: 0, shifts: [], requests: [] };
  try {
    new PerformanceObserver((list) => {
      for (const entry of list.getEntries()) window.__h1.longTasks.push(entry.duration);
    }).observe({ type: "longtask", buffered: true });
    new PerformanceObserver((list) => {
      for (const entry of list.getEntries()) {
        if (!entry.hadRecentInput) {
          window.__h1.cls += entry.value;
          window.__h1.shifts.push({ value: entry.value, t: Math.round(entry.startTime),
            sources: (entry.sources || []).slice(0, 3).map((s) => ({
              tag: s.node?.tagName, cls: String(s.node?.className || '').slice(0, 60), id: s.node?.id })) });
        }
      }
    }).observe({ type: "layout-shift", buffered: true });
  } catch (_) {}
})();
"""


CONTRAST_JS = r"""
() => {
  const parse = (c) => {
    const m = String(c || "").match(/rgba?\(([^)]+)\)/);
    if (!m) return null;
    const p = m[1].split(/[ ,/]+/).filter(Boolean).map(Number);
    return { r: p[0], g: p[1], b: p[2], a: p.length > 3 ? p[3] : 1 };
  };
  const blend = (fg, bg) => ({
    r: fg.r * fg.a + bg.r * (1 - fg.a),
    g: fg.g * fg.a + bg.g * (1 - fg.a),
    b: fg.b * fg.a + bg.b * (1 - fg.a), a: 1,
  });
  const lum = (c) => {
    const f = (v) => { v /= 255; return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4); };
    return 0.2126 * f(c.r) + 0.7152 * f(c.g) + 0.0722 * f(c.b);
  };
  const ratio = (a, b) => {
    const l1 = lum(a), l2 = lum(b);
    return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
  };
  const bgFor = (el) => {
    const chain = [];
    let node = el;
    while (node) {
      const s = getComputedStyle(node);
      const c = parse(s.backgroundColor);
      if (c && c.a > 0) chain.push(c);
      node = node.parentElement;
    }
    let bg = { r: 255, g: 255, b: 255, a: 1 };
    for (const c of chain.reverse()) bg = blend(c, bg);
    return bg;
  };
  const selectors = [
    ".page-heading", ".page-description", ".eyebrow", ".section-title", ".section-note",
    ".muted", ".kpi-label", ".kpi-value", ".btn", ".btn-quiet", ".field", ".tag",
    ".event-copy span", ".event-copy strong", ".studio-home-meta", ".studio-hero-label",
    ".studio-hero-amount", ".studio-hero-note", ".wallet-note", ".wallet-transaction-title",
    ".wallet-transaction-meta", ".wallet-transaction-value strong", ".wallet-transaction-value span",
    ".product-title", ".product-price", ".product-meta", ".sidebar-link", ".nav-item",
    ".studio-period-trigger", ".studio-period-option", ".funnel-note", ".metric-name",
    ".compact-rank-detail", ".connection-name", ".connection-state",
  ];
  const seen = [];
  for (const selector of selectors) {
    const el = Array.from(document.querySelectorAll(selector)).find((node) =>
      node.offsetParent !== null && node.getClientRects().length > 0 && (node.innerText || "").trim());
    if (!el) continue;
    const style = getComputedStyle(el);
    const fg = parse(style.color);
    if (!fg || fg.a === 0) continue;
    const bg = bgFor(el);
    const fgBlended = blend(fg, bg);
    const contrast = ratio(fgBlended, bg);
    const fontSize = parseFloat(style.fontSize) || 14;
    const weight = Number(style.fontWeight) || 500;
    const large = fontSize >= 24 || (fontSize >= 18.66 && weight >= 700);
    const threshold = large ? 3 : 4.5;
    seen.push({
      selector, contrast: Math.round(contrast * 100) / 100, threshold,
      pass: contrast >= threshold - 0.02, fontSize, weight,
      sample: (el.innerText || "").trim().slice(0, 40),
    });
  }
  return seen;
}
"""

SMOOTH_JS = r"""
async () => {
  const root = document.scrollingElement || document.documentElement;
  const max = Math.max(0, root.scrollHeight - window.innerHeight);
  const frames = [];
  let last = performance.now();
  for (let i = 0; i <= 28; i++) {
    window.scrollTo(0, Math.round(max * i / 28));
    await new Promise((resolve) => requestAnimationFrame((ts) => {
      frames.push(ts - last); last = ts; resolve();
    }));
  }
  window.scrollTo(0, 0);
  return frames;
}
"""


def shot(page, out: Path, combo: str, name: str) -> str:
    path = out / "screenshots" / combo / f"{name}.jpg"
    path.parent.mkdir(parents=True, exist_ok=True)
    page.wait_for_timeout(180)
    page.screenshot(path=str(path), type="jpeg", quality=78, full_page=False)
    return str(path.relative_to(out))


def nav(page, view_name: str) -> None:
    visible = page.locator(f'[data-view="{view_name}"]:visible')
    if visible.count() > 0:
        visible.first.click()
    else:
        page.locator("[data-more-toggle]:visible").first.click()
        page.locator(f'#more-menu [data-view="{view_name}"]').click()
    page.wait_for_timeout(120)


def pick_period(page, select_id: str, option_text: str, expected_url_fragment: str | None = None,
                api_log: list | None = None) -> None:
    trigger = page.locator(f"#{select_id} + .studio-period-trigger")
    assert trigger.count() == 1, f"enhanced trigger missing for #{select_id}"
    assert page.locator(f"#{select_id}").get_attribute("hidden") is not None, "native select not hidden"
    trigger.click()
    page.wait_for_function("() => document.getElementById('studio-period-dialog')?.open === true")
    options = page.locator("#studio-period-options .studio-period-option")
    assert options.count() >= 2, "period dialog options missing"
    selected = page.locator('#studio-period-options .studio-period-option[aria-pressed="true"]')
    assert selected.count() >= 1, "period dialog has no selected option"
    if expected_url_fragment:
        with page.expect_response(lambda r: expected_url_fragment in r.url and r.status == 200):
            page.locator("#studio-period-options .studio-period-option", has_text=option_text).first.click()
    else:
        page.locator("#studio-period-options .studio-period-option", has_text=option_text).first.click()
    page.wait_for_function("() => document.getElementById('studio-period-dialog')?.open === false")
    page.wait_for_timeout(220)
    assert page.evaluate("() => document.activeElement?.classList.contains('studio-period-trigger')"), "focus not restored"


def overflow(page) -> dict:
    return page.evaluate("""() => ({
      scrollWidth: document.documentElement.scrollWidth,
      bodyScrollWidth: document.body.scrollWidth,
      innerWidth: window.innerWidth,
    })""")


def audit_contrast(page) -> list[dict]:
    return page.evaluate(CONTRAST_JS)


def run_combo(browser, base: str, out: Path, results: Results, name: str, width: int, height: int,
              theme: str, png: bytes, console_log: list, bad_requests: list, api_requests: list):
    combo = f"{name}-{theme}"
    reset_backend(base)
    init_script = INIT_SCRIPT_TEMPLATE % (json.dumps(signed_init_data(777)), json.dumps(theme))
    context = browser.new_context(viewport={"width": width, "height": height}, device_scale_factor=2,
                                  is_mobile=width < 760, has_touch=width < 760, locale="ru-RU")

    def handle_route(route):
        url = route.request.url
        if "telegram-web-app.js" in url:
            route.fulfill(status=200, content_type="application/javascript", body="")
            return
        if url.startswith("https://cdn.playerok.com/products/good.png"):
            route.fulfill(status=200, content_type="image/png", body=png)
            return
        if url.startswith("https://cdn.playerok.com/products/broken.png"):
            route.fulfill(status=404, content_type="text/plain", body="not found")
            return
        if "cdn.playerok.com" in url or "evil.example.test" in url:
            bad_requests.append(url)
            route.abort()
            return
        route.continue_()

    context.route("**/*", handle_route)
    context.add_init_script(init_script)
    page = context.new_page()
    combo_console = []
    page.on("console", lambda msg: combo_console.append(f"{msg.type}: {msg.text}") if msg.type in {"error", "warning"} else None)
    page.on("pageerror", lambda err: combo_console.append(f"pageerror: {err}"))
    page.on("request", lambda req: api_requests.append(req.url) if "/api/" in req.url else None)

    try:
        page.goto(base + "/", wait_until="load", timeout=30_000)
        page.wait_for_selector("#studio-home-chart .studio-plot-point", timeout=20_000)
        page.wait_for_timeout(400)
        startup_cls = page.evaluate("() => window.__h1.cls")
        results.add(combo, "load", "PASS", f"real frontend served; bootstrap OK; chart rendered; initial CLS={startup_cls:.4f}")

        # --- Home: chart tap, period picker, theme -------------------------
        points = page.locator("#studio-home-chart .studio-plot-point")
        assert points.count() == 7, f"expected 7 weekday points, got {points.count()}"
        points.nth(2).click()
        caption = page.locator("#studio-home-chart [data-plot-caption]").inner_text()
        assert "Среда" in caption and "15" in caption, f"chart caption wrong: {caption}"
        pressed = page.locator('#studio-home-chart [data-plot-index][aria-pressed="true"]')
        assert pressed.count() == 1 and pressed.first.get_attribute("data-plot-index") == "2"
        results.add(combo, "chart_tap_home", "PASS", f"tap point -> {caption}")

        pick_period(page, "studio-home-period", "7 дней", "/api/seller-tools/heatmap?days=7")
        page.wait_for_selector("#studio-home-chart .studio-plot-point", timeout=10000)
        trigger_text = page.locator("#studio-home-period + .studio-period-trigger").inner_text()
        assert "7 дней" in trigger_text, f"period trigger text not updated: {trigger_text}"
        results.add(combo, "period_picker_home", "PASS",
                    "sheet opens, 30->7 commits select change once, triggers days=7 request, focus restored")

        # theme toggle
        before_theme = page.evaluate("() => document.documentElement.dataset.theme")
        assert before_theme == theme, f"initial theme {before_theme} != {theme}"
        page.locator("#theme-toggle").click()
        page.wait_for_timeout(200)
        after_theme = page.evaluate("() => document.documentElement.dataset.theme")
        assert after_theme == ("light" if theme == "dark" else "dark"), "theme toggle failed"
        page.locator("#theme-toggle").click()
        page.wait_for_timeout(200)
        assert page.evaluate("() => document.documentElement.dataset.theme") == theme
        results.add(combo, "theme_toggle", "PASS", f"local theme toggles {theme}<->other and restores")

        # contrast & overflow on home in requested theme
        all_contrast = audit_contrast(page)
        ov = overflow(page)
        assert ov["scrollWidth"] <= ov["innerWidth"] + 1, f"home horizontal overflow {ov}"
        results.add(combo, "home_layout", "PASS", f"no horizontal overflow; width={ov['innerWidth']}")
        shot(page, out, combo, "home")

        # --- Analytics + finance period -------------------------------------
        nav(page, "analytics")
        page.wait_for_function("() => document.querySelector('#analytics-results')?.innerText.includes('Продажи и возвраты за всё время')", timeout=15000)
        page.wait_for_selector("#finance-period + .studio-period-trigger", timeout=15000)
        pick_period(page, "finance-period", "90 дней", "/api/finance?days=90")
        page.wait_for_function("() => document.querySelector('#finance-content')?.innerText.includes('Период:')", timeout=10000)
        all_contrast += audit_contrast(page)
        ov = overflow(page)
        assert ov["scrollWidth"] <= ov["innerWidth"] + 1, f"analytics overflow {ov}"
        results.add(combo, "analytics_finance_period", "PASS", "analytics loaded; finance period sheet -> 90 days")
        shot(page, out, combo, "analytics")

        # --- Items: photos + dynamic listing form ---------------------------
        api_requests.clear()
        nav(page, "items")
        page.wait_for_selector("#items-results .product-card", timeout=15000)
        page.wait_for_timeout(600)
        photo_state = page.evaluate("""() => Array.from(document.querySelectorAll('#items-results .product-card')).map((card) => {
          const mark = card.querySelector('.studio-product-mark');
          const img = card.querySelector('[data-item-photo]');
          return { initials: mark?.innerText.trim(), hasImg: !!img,
            src: img?.getAttribute('src') || null,
            loaded: !!img && img.complete && img.naturalWidth > 0,
            referrer: img?.getAttribute('referrerpolicy') || null };
        })""")
        by_src = {row["src"]: row for row in photo_state if row["src"]}
        assert any(r["loaded"] and r["src"].endswith("good.png") for r in photo_state), f"good photo not loaded: {photo_state}"
        assert not any(r["src"] and r["src"].endswith("broken.png") for r in photo_state), "broken img not removed"
        assert sum(1 for r in photo_state if r["hasImg"]) == 1, f"unsafe photos rendered: {photo_state}"
        assert all(r["initials"] for r in photo_state), "initials fallback missing"
        assert not any("unsafe" in url or "evil.example" in url for url in bad_requests), f"unsafe image requested: {bad_requests}"
        results.add(combo, "product_photo_fallback", "PASS",
                    "allowed photo loads; 404 image removed leaving initials; http/foreign hosts not rendered or requested")

        # dynamic listing form
        page.locator("details.studio-import summary").first.click()
        page.locator("#listing-game-search").fill("PUBG")
        page.locator("#listing-game-search-btn").click()
        page.wait_for_function("() => Array.from(document.querySelectorAll('#listing-game option')).some(o => o.textContent.includes('PUBG'))", timeout=10000)
        pick_period(page, "listing-game", "PUBG Mobile")
        page.wait_for_function("() => Array.from(document.querySelectorAll('#listing-category option')).some(o => o.textContent.includes('Аккаунты'))", timeout=10000)
        pick_period(page, "listing-category", "Аккаунты")
        page.wait_for_function("() => Array.from(document.querySelectorAll('#listing-obtaining option')).some(o => o.textContent.includes('Передача вручную'))", timeout=10000)
        pick_period(page, "listing-obtaining", "Передача вручную")
        page.wait_for_selector("#listing-option-fields select[data-listing-option-group]", state="attached", timeout=10000)
        page.wait_for_function("() => document.querySelector('#listing-option-fields select[data-listing-option-group] + .studio-period-trigger') !== null", timeout=5000)
        pick_period(page, page.locator("#listing-option-fields select[data-listing-option-group]").first.get_attribute("id") or "listing-option-group-0",
                    "Россия") if page.locator("#listing-option-fields select[data-listing-option-group]").first.get_attribute("id") else None
        if not page.locator("#listing-option-fields select[data-listing-option-group]").first.get_attribute("id"):
            # Selects rendered dynamically have no id; click their enhanced trigger directly.
            trigger = page.locator("#listing-option-fields select[data-listing-option-group] + .studio-period-trigger").first
            trigger.click()
            page.wait_for_function("() => document.getElementById('studio-period-dialog')?.open === true")
            page.locator("#studio-period-options .studio-period-option", has_text="Россия").first.click()
            page.wait_for_function("() => document.getElementById('studio-period-dialog')?.open === false")
        page.wait_for_function("() => document.querySelector('#listing-data-fields')?.innerText.includes('Регион аккаунта')", timeout=10000)
        template_disabled = page.locator("#listing-template").is_disabled()
        assert not template_disabled, "template button stayed disabled after full selection"
        results.add(combo, "dynamic_listing_form", "PASS",
                    "search->game->category->obtaining->option dynamic selects enhanced and updated; required fields shown; template enabled")
        all_contrast += audit_contrast(page)
        ov = overflow(page)
        assert ov["scrollWidth"] <= ov["innerWidth"] + 1, f"items overflow {ov}"
        shot(page, out, combo, "items")
        page.locator("details.studio-import summary").first.click()
        page.evaluate("() => window.scrollTo(0, 0)")
        shot(page, out, combo, "items_top")

        # --- Competitors: compactness + dynamic selects + own item search ----
        nav(page, "competitors")
        page.wait_for_selector("#competitor-watch-list .competitor-compact", timeout=15000)
        page.wait_for_function("() => document.querySelector('#competitor-recommendations')?.innerText.includes('PUBG Mobile')", timeout=15000)
        compact = page.evaluate("""() => {
          const cards = Array.from(document.querySelectorAll('#competitor-watch-list .competitor-compact'));
          return cards.map((card) => {
            const c = card.getBoundingClientRect();
            const fields = Array.from(card.querySelectorAll('input.field, select.field, .studio-value-trigger, .field-row .field')).filter((el) => el.offsetParent !== null);
            const outside = fields.filter((el) => { const r = el.getBoundingClientRect(); return r.left < c.left - 1 || r.right > c.right + 1; }).length;
            const minWidth = Math.min(...fields.map((el) => el.getBoundingClientRect().width));
            const maxHeight = Math.max(...fields.map((el) => el.getBoundingClientRect().height));
            const grid = card.querySelector('.competitor-grid');
            const gridStyle = grid ? getComputedStyle(grid) : null;
            const gap = gridStyle ? parseFloat(gridStyle.rowGap) : 0;
            return { height: Math.round(c.height), fields: fields.length, outside, minWidth: Math.round(minWidth),
              maxFieldHeight: Math.round(maxHeight), gridGap: Number.isFinite(gap) ? gap : 0,
              columns: gridStyle ? gridStyle.gridTemplateColumns.split(' ').length : 0 };
          });
        }""")
        assert all(row["outside"] == 0 for row in compact), f"competitor fields overflow card: {compact}"
        assert all(row["columns"] == 2 for row in compact), f"competitor grid not compact 2-col: {compact}"
        assert all(row["minWidth"] >= 70 for row in compact), f"competitor fields too narrow: {compact}"
        assert all(row["maxFieldHeight"] <= 56 for row in compact), f"competitor fields too tall: {compact}"
        assert all(row["gridGap"] <= 10 for row in compact), f"competitor gaps not compact: {compact}"
        results.add(combo, "competitor_compact_fields", "PASS",
                    f"2-col compact grid, 44px fields, gap<=10px, no overflow; card heights={[row['height'] for row in compact]}")

        trigger7 = page.locator('[data-own-item="7"] + .studio-period-trigger')
        assert trigger7.count() == 1, "competitor dynamic select not enhanced"
        assert page.locator('[data-own-item="7"]').get_attribute("hidden") is not None
        trigger7.click()
        page.wait_for_function("() => document.getElementById('studio-period-dialog')?.open === true")
        assert page.locator("#studio-period-options .studio-period-option").count() >= 1
        page.locator("#studio-period-close").click()
        page.wait_for_function("() => document.getElementById('studio-period-dialog')?.open === false")
        page.locator('[data-own-search="7"]').fill("PUBG")
        page.locator('[data-search-own-item="7"]').click()
        page.wait_for_function("() => document.querySelector('[data-own-search-result=\"7\"]')?.innerText.includes('Найдено: 2')", timeout=10000)
        results.add(combo, "competitor_dynamic_forms", "PASS",
                    "async-loaded select enhanced to sheet; own-item search populates 2 options")
        all_contrast += audit_contrast(page)
        ov = overflow(page)
        assert ov["scrollWidth"] <= ov["innerWidth"] + 1, f"competitors overflow {ov}"
        shot(page, out, combo, "competitors")

        # --- Wallet pagination + partial + error ----------------------------
        api_requests.clear()
        nav(page, "wallet")
        page.wait_for_function("() => document.querySelector('#seller-transactions-content')?.innerText.includes('Показано 7')", timeout=15000)
        wallet_rows = page.locator("#seller-transactions-content .wallet-transaction").count()
        assert wallet_rows == 7, f"expected deduped 7 wallet rows, got {wallet_rows}"
        assert "загружено 7" in page.locator("#seller-transactions-content").inner_text()
        assert page.locator("#seller-transactions-more").count() == 0
        wallet_cursor_calls = [u for u in api_requests if "/api/seller/transactions" in u]
        assert len(wallet_cursor_calls) == 3, f"expected 3 cursor pages, got {wallet_cursor_calls}"
        results.add(combo, "wallet_pagination", "PASS", "3 pages auto-loaded, duplicate tx-3 deduped, 7 unique rows")
        ov = overflow(page)
        assert ov["scrollWidth"] <= ov["innerWidth"] + 1, f"wallet overflow {ov}"
        shot(page, out, combo, "wallet_normal")

        control(base, "wallet_partial")
        page.locator("#seller-transactions-refresh").click()
        page.wait_for_function("() => document.querySelector('#seller-transactions-content')?.innerText.includes('Учтены только доступные записи.')", timeout=15000)
        partial_text = page.locator("#seller-transactions-content").inner_text()
        assert "История неполная." in partial_text and "Показано 4" in partial_text
        results.add(combo, "wallet_partial", "PASS", "repeated cursor stopped, partial coverage warning shown, 4 rows")

        control(base, "wallet_rate_limit")
        page.locator("#seller-transactions-refresh").click()
        page.wait_for_function("() => document.querySelector('#seller-transactions-content')?.innerText.includes('Ранее загруженные операции оставлены на экране.')", timeout=15000)
        assert page.locator("#seller-transactions-content .wallet-transaction").count() == 4
        assert page.locator("#seller-transactions-retry").count() == 1
        assert "ограничил частоту" in page.locator("#seller-transactions-content").inner_text()
        results.add(combo, "wallet_error_429", "PASS", "429 on page 2 keeps 4 rows, shows error + retry")

        control(base, "wallet_forbidden")
        page.locator("#seller-transactions-refresh").click()
        page.wait_for_function("() => document.querySelector('#seller-transactions-content')?.innerText.includes('Playerok запрещает чтение полного журнала операций')", timeout=15000)
        assert page.locator("#seller-transactions-content .wallet-transaction").count() == 0
        results.add(combo, "wallet_error_403", "PASS", "403 code shows explicit Playerok restriction state, no stale rows")
        all_contrast += audit_contrast(page)
        shot(page, out, combo, "wallet_error_403")
        control(base, "normal")

        # --- Tools: heatmap bars + reviews pagination/partial/error ----------
        api_requests.clear()
        nav(page, "tools")
        page.wait_for_selector("#heatmap-content [data-chart-index]", timeout=15000)
        bar = page.locator('#heatmap-content [data-chart-index="5"]')
        bar.click()
        detail = page.locator("#heatmap-content [data-chart-detail]").inner_text()
        assert "05:00" in detail and "подтверждённых продаж" in detail, f"heatmap detail wrong: {detail}"
        pressed = page.locator('#heatmap-content [data-chart-index][aria-pressed="true"]')
        assert pressed.count() == 1 and pressed.first.get_attribute("data-chart-index") == "5"
        results.add(combo, "chart_tap_heatmap", "PASS", f"bar tap -> {detail}")

        page.wait_for_function("() => document.querySelectorAll('#seller-reviews-content .chat-message').length >= 3", timeout=15000)
        initial_reviews = page.locator("#seller-reviews-content .chat-message").count()
        assert initial_reviews in (3, 5), f"initial reviews {initial_reviews} (declined must be filtered, duplicates deduped)"
        more = page.locator("#seller-reviews-more")
        if more.count() > 0:
            more.scroll_into_view_if_needed()
            page.wait_for_timeout(500)
            if page.locator("#seller-reviews-more").count() > 0 and page.locator("#seller-reviews-content .chat-message").count() < 5:
                page.locator("#seller-reviews-more").click()
        page.wait_for_function("() => document.querySelectorAll('#seller-reviews-content .chat-message').length === 5", timeout=15000)
        reviews_text = page.locator("#seller-reviews-content").inner_text()
        assert "№4" not in reviews_text, "declined review leaked"
        assert "Загружено" in reviews_text and "опубликованных" in reviews_text
        assert any(t.strip() == "5" for t in page.locator("#seller-reviews-content .kpi-value").all_inner_texts())
        assert page.locator("#seller-reviews-more").count() == 0
        review_calls = [u for u in api_requests if "/api/seller/reviews" in u]
        assert len(review_calls) == 3, f"reviews cursor replay: {review_calls}"
        results.add(combo, "reviews_pagination", "PASS",
                    f"approved-only dedupe, {initial_reviews}->5 reviews via 3 cursor pages once each, DECLINED filtered")

        control(base, "reviews_partial")
        page.locator("#seller-reviews-refresh").click()
        page.wait_for_function("() => document.querySelector('#seller-reviews-content')?.innerText.includes('Playerok не продвинул историю отзывов.')", timeout=15000)
        assert page.locator("#seller-reviews-content .chat-message").count() == 3
        assert page.locator("#seller-reviews-more").count() == 0
        results.add(combo, "reviews_partial", "PASS", "stalled cursor detected, warning shown, no replay")

        control(base, "reviews_error")
        page.locator("#seller-reviews-refresh").click()
        page.wait_for_selector("#seller-reviews-retry", timeout=15000)
        err_text = page.locator("#seller-reviews-content").inner_text()
        assert "ограничил частоту" in err_text
        results.add(combo, "reviews_error", "PASS", "429 shows error panel with retry action")
        control(base, "normal")
        page.locator("#seller-reviews-retry").click()
        page.wait_for_function("() => document.querySelectorAll('#seller-reviews-content .chat-message').length >= 3", timeout=15000)
        results.add(combo, "reviews_retry", "PASS", "retry after error reloads reviews")
        all_contrast += audit_contrast(page)
        ov = overflow(page)
        assert ov["scrollWidth"] <= ov["innerWidth"] + 1, f"tools overflow {ov}"
        page.locator("#seller-reviews-content").scroll_into_view_if_needed()
        shot(page, out, combo, "tools_reviews")
        page.evaluate("() => window.scrollTo(0, 0)")
        shot(page, out, combo, "tools_top")

        # --- Account / store switch -----------------------------------------
        api_requests.clear()
        nav(page, "account")
        page.wait_for_selector('[data-connection-switch="2"]', timeout=15000)
        assert "Основной магазин" in page.locator("#topbar-connection-label").inner_text()
        page.locator('[data-connection-switch="2"]').click()
        page.wait_for_function("() => document.querySelector('#topbar-connection-label')?.innerText.includes('Второй магазин')", timeout=15000)
        assert page.locator("#toast").inner_text().strip() != ""
        switch_calls = [u for u in api_requests if "/api/accounts/active" in u]
        assert len(switch_calls) == 1, f"switch call missing: {switch_calls}"
        page.wait_for_selector('[data-connection-switch="1"]', timeout=15000)
        assert page.locator('[data-connection-switch="2"]').count() == 0
        nav(page, "home")
        page.wait_for_function("() => (document.querySelector('.studio-hero-amount')?.innerText || '').replace(/\\s/g, '').includes('48900')", timeout=15000)
        results.add(combo, "store_switch", "PASS",
                    "account switch -> POST /api/accounts/active -> bootstrap reset -> topbar and revenue reflect second store")
        nav(page, "account")
        page.wait_for_selector('[data-connection-switch="1"]', timeout=15000)
        page.locator('[data-connection-switch="1"]').click()
        page.wait_for_function("() => document.querySelector('#topbar-connection-label')?.innerText.includes('Основной магазин')", timeout=15000)
        page.wait_for_timeout(300)
        all_contrast += audit_contrast(page)
        shot(page, out, combo, "account")

        # --- Contrast summary & smoothness ----------------------------------
        failures = [row for row in all_contrast if not row["pass"]]
        min_ratio = min((row["contrast"] for row in all_contrast), default=0)
        if failures:
            results.add(combo, "contrast", "FAIL",
                        f"{len(failures)} below threshold; min={min_ratio}", defects=failures[:12])
        else:
            results.add(combo, "contrast", "PASS",
                        f"{len(all_contrast)} visible text/control samples meet WCAG AA; min={min_ratio}")

        frames = page.evaluate(SMOOTH_JS)
        frames_sorted = sorted(frames)
        p95 = frames_sorted[max(0, int(len(frames_sorted) * 0.95) - 1)] if frames else 0
        perf = page.evaluate("() => ({longTasks: window.__h1.longTasks.length, maxLong: Math.max(0, ...window.__h1.longTasks), cls: window.__h1.cls, shifts: window.__h1.shifts.slice(-10)})")
        metrics = {"frames": len(frames), "avgFrameMs": round(sum(frames) / max(1, len(frames)), 1),
                   "p95FrameMs": round(p95, 1), "maxFrameMs": round(max(frames), 1),
                   "startupCls": round(startup_cls, 4), **perf}
        smooth_pass = metrics["p95FrameMs"] <= 100 and metrics["startupCls"] < 0.1
        results.add(combo, "smoothness", "PASS" if smooth_pass else "FAIL",
                    f"scroll frames={metrics['avgFrameMs']}ms avg / {metrics['p95FrameMs']}ms p95; "
                    f"startup CLS={metrics['startupCls']:.4f}; session CLS={metrics['cls']:.4f}; "
                    f"longTasks={metrics['longTasks']} max={metrics['maxLong']:.0f}ms",
                    metrics=metrics)

        expected_statuses = ("404 (Not Found)", "429 (Too Many Requests)", "403 (Forbidden)")
        unexpected = [line for line in combo_console
                      if "broken.png" not in line and not any(code in line for code in expected_statuses)]
        if unexpected:
            results.add(combo, "console", "FAIL", f"unexpected console errors: {unexpected[:5]}", defects=unexpected[:10])
        else:
            results.add(combo, "console", "PASS", "no unexpected console errors/pageerrors")
        console_log.extend(f"{combo}: {line}" for line in combo_console)
    except Exception as error:  # noqa: BLE001 — record honest failure with evidence
        results.add(combo, "combo_suite", "FAIL", f"{type(error).__name__}: {error}",
                    console=combo_console[-10:])
        try:
            shot(page, out, combo, "failure")
        except Exception:  # noqa: BLE001
            pass
    finally:
        results.save()
        context.close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default=BASE_DEFAULT)
    parser.add_argument("--out", default="docs/audits/2026-12-30-h1-ui-acceptance")
    parser.add_argument("--spawn-server", action="store_true")
    parser.add_argument("--only", default="", help="comma list e.g. 360x800-dark,desktop-light")
    args = parser.parse_args()

    base = args.base_url.rstrip("/")
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    server = None
    if args.spawn_server:
        port = int(base.rsplit(":", 1)[-1])
        if not port_open(port):
            server = subprocess.Popen([sys.executable, "-m", "tests.ui.h1_mock_server", "--port", str(port)],
                                      stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
            deadline = time.time() + 15
            while time.time() < deadline and not port_open(port):
                time.sleep(0.2)
            if not port_open(port):
                raise SystemExit("mock server did not start")

    png = solid_png()
    results = Results(out)
    console_log, bad_requests, api_requests = [], [], []
    combos = [
        ("360x800", 360, 800, "dark"),
        ("360x800", 360, 800, "light"),
        ("390x844", 390, 844, "dark"),
        ("390x844", 390, 844, "light"),
        ("desktop", 1280, 800, "dark"),
        ("desktop", 1280, 800, "light"),
    ]
    if args.only:
        wanted = {item.strip() for item in args.only.split(",") if item.strip()}
        combos = [row for row in combos if f"{row[0]}-{row[3]}" in wanted]
    executable = next((path for path in CHROME_CANDIDATES if path and Path(path).exists()), None)
    try:
        with sync_playwright() as pw:
            launch_args = {"headless": True, "args": ["--no-sandbox"]}
            if executable:
                launch_args["executable_path"] = executable
            browser = pw.chromium.launch(**launch_args)
            for name, width, height, theme in combos:
                run_combo(browser, base, out, results, name, width, height, theme, png,
                          console_log, bad_requests, api_requests)
            browser.close()
    finally:
        if server is not None:
            server.terminate()
            server.wait(timeout=10)

    (out / "console.log").write_text("\n".join(console_log), encoding="utf-8")
    passed = sum(1 for row in results.rows if row["status"] == "PASS")
    failed = sum(1 for row in results.rows if row["status"] == "FAIL")
    summary = {"passed": passed, "failed": failed,
               "bad_requests": bad_requests, "api_calls": len(api_requests)}
    (out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())