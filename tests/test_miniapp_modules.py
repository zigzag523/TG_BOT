"""Структура и загрузка ES-модулей Mini App (P1-05).

`bot/miniapp/static/app.js` раньше был монолитом на 3 717 строк; теперь это точка входа,
а экраны живут в `static/js/`. Тесты фиксируют:

* модульность (размеры файлов, наличие точки входа и `package.json` с `type=module`);
* целостность графа импортов (каждый импорт существует как экспорт, нет дублей экспорта);
* загрузку всех модулей в Node с заглушкой DOM/Telegram — это ловит циклы, TDZ и забытые
  импорты, которые `node --check` не видит.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from urllib.parse import urlsplit

STATIC = Path(__file__).resolve().parents[1] / "bot" / "miniapp" / "static"
ENTRY = STATIC / "app.js"
MODULES = sorted(STATIC.rglob("*.js"))

IMPORT_RE = re.compile(r"^import\s*\{([^}]*)\}\s*from\s*[\"']([^\"']+)[\"'];", re.M)
EXPORT_RE = re.compile(r"^export\s+(?:async\s+)?(?:function|class|const|let|var)\s+([A-Za-z_$][\w$]*)", re.M)

def strip_js(text: str) -> str:
    """Убирает комментарии и текст строк/шаблонов, оставляя код внутри `${...}`."""
    out, i, n = [], 0, len(text)
    while i < n:
        char = text[i]
        if char == "/" and i + 1 < n and text[i + 1] == "/":
            end = text.find("\n", i)
            i = n if end < 0 else end
        elif char == "/" and i + 1 < n and text[i + 1] == "*":
            end = text.find("*/", i + 2)
            i = n if end < 0 else end + 2
        elif char in "\"'":
            quote, i = char, i + 1
            while i < n and text[i] != quote:
                i += 2 if text[i] == "\\" else 1
            i += 1
        elif char == "`":
            i += 1
            while i < n and text[i] != "`":
                if text[i] == "\\":
                    i += 2
                elif text[i:i + 2] == "${":
                    depth, i = 1, i + 2
                    start = i
                    while i < n and depth:
                        depth += {"{": 1, "}": -1}.get(text[i], 0)
                        i += 1
                    out.append(" " + strip_js(text[start:i - 1]) + " ")
                else:
                    i += 1
            i += 1
        elif char == "/":
            i += 1
            while i < n and text[i] not in "/\n":
                i += 2 if text[i] == "\\" else 1
            i += 1
        else:
            out.append(char)
            i += 1
    return "".join(out)


IDENT = re.compile(r"[A-Za-z_$][\w$]*")
CALL = re.compile(r"(?<![\w.$])([A-Za-z_$][\w$]*)\s*\(")
JS_KEYWORDS = set("""if for while switch catch function return new typeof delete void await async do else
try finally with throw case in of instanceof yield class extends super import export const let var
default break continue this null true false undefined static get set""".split())
JS_GLOBALS = set("""Set Map WeakMap WeakSet Number String Object Array JSON Math Date Intl Promise Error
TypeError RangeError RegExp Boolean Symbol BigInt parseInt parseFloat isNaN isFinite encodeURIComponent
decodeURIComponent setTimeout clearTimeout setInterval clearInterval queueMicrotask fetch FormData Blob
File FileReader URL URLSearchParams AbortController AbortSignal crypto alert confirm prompt
structuredClone requestAnimationFrame cancelAnimationFrame console window document localStorage
sessionStorage navigator performance CustomEvent Event Image TextDecoder TextEncoder atob btoa
matchMedia open close print Uint8Array Uint16Array Uint32Array Int8Array Int16Array Float32Array
Float64Array WebSocket MutationObserver IntersectionObserver ResizeObserver getComputedStyle""".split())
DECLARATION_PATTERNS = (
    re.compile(r"function\s+([A-Za-z_$][\w$]*)"),
    re.compile(r"class\s+([A-Za-z_$][\w$]*)"),
    re.compile(r"\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)"),
    re.compile(r"([A-Za-z_$][\w$]*)\s*=>"),
    re.compile(r"\bcatch\s*\(\s*([A-Za-z_$][\w$]*)"),
    re.compile(r"([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?(?:function|\()"),
)
PARAM_LISTS = (re.compile(r"function\s*[A-Za-z_$]*\s*\(([^)]*)\)", re.S),
               re.compile(r"\(([^()]*)\)\s*=>"))


EXPECTED_SCREENS = {
    "home": "renderHome",
    "items": "renderItems",
    "crm": "renderCrm",
    "operations": "renderOperations",
    "analytics": "renderAnalytics",
    "tools": "renderTools",
    "wallet": "renderWallet",
    "delivery": "renderDelivery",
    "competitors": "renderCompetitors",
    "plugins": "renderPlugins",
    "account": "renderAccount",
}

SMOKE_SCRIPT = r"""
const listeners = [];
const element = () => ({
  innerHTML: "", textContent: "", dataset: {}, style: {}, hidden: false, disabled: false,
  classList: { add() {}, remove() {}, toggle() {} },
  setAttribute() {}, removeAttribute() {}, getAttribute() { return null; },
  addEventListener(type, fn) { listeners.push([type, fn]); },
  removeEventListener() {},
  querySelector() { return null; }, querySelectorAll() { return []; },
  appendChild() {}, insertAdjacentHTML() {}, click() {}, focus() {}, scrollIntoView() {},
});
const nodes = new Map();
globalThis.document = {
  body: element(),
  getElementById(id) { if (!nodes.has(id)) nodes.set(id, element()); return nodes.get(id); },
  querySelector(selector) {
    if (selector === "[data-more-toggle]" || selector === "[data-more-close]") {
      return this.getElementById(selector);
    }
    return null;
  },
  querySelectorAll() { return []; },
  addEventListener(type, fn) { listeners.push([type, fn]); },
  createElement() { return element(); },
};
globalThis.window = {
  location: { origin: "http://localhost", href: "http://localhost/", search: "", hash: "" },
  localStorage: { getItem() { return null; }, setItem() {}, removeItem() {} },
  matchMedia() { return { matches: false, addEventListener() {}, removeEventListener() {} }; },
  setTimeout, clearTimeout, setInterval, clearInterval,
  addEventListener() {}, scrollTo() {},
  crypto: { randomUUID: () => "00000000-0000-4000-8000-000000000000" },
  Telegram: null,
};
globalThis.fetch = async () => ({ ok: true, status: 200, headers: { get: () => null },
  text: async () => "{}", json: async () => ({}) });

const base = process.argv[2];
const core = await import(`${base}/js/core.js?v=202`);
if (core.state.active !== "home") throw new Error("state.active != home");
if (core.esc("<x>") !== "&lt;x&gt;") throw new Error("esc сломан");
const expectedMoney = `${new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 2 }).format(1234.5)} ₽`;
if (core.money(1234.5) !== expectedMoney) throw new Error("money сломан");

const screens = JSON.parse(process.argv[3]);
for (const [name, fn] of Object.entries(screens)) {
  const mod = await import(`${base}/js/screens/${name}.js?v=203`);
  if (typeof mod[fn] !== "function") throw new Error(`${name}: нет ${fn}`);
}
await import(`${base}/app.js?v=258`);
if (!listeners.some(([type]) => type === "keydown")) throw new Error("обвязка событий не выполнена");
if (typeof core.registerAppAction !== "function") throw new Error("нет реестра действий ядра");
if (core.runAppAction("missing-action") !== undefined) throw new Error("реестр действий вернул лишнее");
console.log("mini app modules: OK");
"""


RENDER_SCRIPT = r"""
const el = () => ({
  innerHTML: "", textContent: "", value: "", dataset: {}, style: {}, hidden: false, disabled: false,
  checked: false, children: [], classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
  setAttribute() {}, removeAttribute() {}, getAttribute() { return null; }, remove() {},
  addEventListener() {}, removeEventListener() {}, appendChild() {}, insertAdjacentHTML() {},
  querySelector: () => el(), querySelectorAll: () => [], closest: () => null, click() {}, focus() {},
  scrollIntoView() {}, getBoundingClientRect: () => ({ top: 0, left: 0, width: 0, height: 0 }),
});
const nodes = new Map();
globalThis.document = {
  body: el(), documentElement: el(),
  getElementById(id) { if (!nodes.has(id)) nodes.set(id, el()); return nodes.get(id); },
  querySelector: () => el(), querySelectorAll: () => [], addEventListener() {},
  createElement: () => el(), createTextNode: () => ({}),
};
globalThis.window = {
  location: { origin: "http://localhost", href: "http://localhost/", search: "", hash: "" },
  localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
  setTimeout, clearTimeout, setInterval, clearInterval, addEventListener() {}, scrollTo() {},
  crypto: { randomUUID: () => "00000000-0000-4000-8000-000000000000" },
  Telegram: { WebApp: { initData: "query_id=x&auth_date=1&hash=abc", ready() {}, expand() {},
    setHeaderColor() {}, setBackgroundColor() {}, setBottomBarColor() {}, HapticFeedback: { impactOccurred() {} } } },
};
globalThis.fetch = async () => ({ ok: true, status: 200, headers: { get: () => null },
  json: async () => ({}), text: async () => "{}" });
const rejections = [];
process.on("unhandledRejection", (error) => rejections.push(String((error && error.message) || error)));

const base = process.argv[2];
const core = await import(`${base}/js/core.js?v=202`);
core.state.bootstrap = {
  dashboard: { features: [], connections: [{ id: 1, label: "A", active: true, status: "active" }],
    active_connection_status: "active", plan: "PRO", stats_visible: true },
  user: { id: 1, plan: "PRO" }, telegram_id: 1,
};
const screens = JSON.parse(process.argv[3]);
const failures = [];
for (const [name, fn] of Object.entries(screens)) {
  const mod = await import(`${base}/js/screens/${name}.js?v=203`);
  try { mod[fn](); } catch (error) {
    failures.push(`${name}: ${(error && error.constructor && error.constructor.name) || "Error"}: ${error && error.message}`);
  }
}
await new Promise((resolve) => setTimeout(resolve, 300));
const broken = rejections.filter((message) => /is not defined/.test(message));
if (failures.length || broken.length) {
  console.error("render failures:", failures.join(" | "), "rejections:", broken.join(" | "));
  process.exit(1);
}
console.log("mini app screens render: OK");
"""

class ModuleLayoutTests(unittest.TestCase):
    def test_entry_point_is_small_and_uses_the_module_loader(self):
        html = (STATIC / "index.html").read_text(encoding="utf-8")
        self.assertRegex(html, r'type="module" src="/static/app\.js\?v=\d+"')
        lines = ENTRY.read_text(encoding="utf-8").splitlines()
        self.assertLess(len(lines), 120, "app.js — только точка входа: маршрутизация и обвязка")

    def test_static_directory_declares_es_modules(self):
        package = json.loads((STATIC / "package.json").read_text(encoding="utf-8"))
        self.assertEqual(package.get("type"), "module")
        self.assertTrue(package.get("private"))

    def test_every_screen_has_its_own_module(self):
        for name, function in EXPECTED_SCREENS.items():
            path = STATIC / "js" / "screens" / f"{name}.js"
            self.assertTrue(path.exists(), f"нет модуля экрана {name}")
            text = path.read_text(encoding="utf-8")
            self.assertTrue(re.search(rf"export (?:async )?function {function}\(", text),
                            f"{path.name}: нет экспорта {function}")

    def test_modules_stay_small(self):
        for path in MODULES:
            lines = len(path.read_text(encoding="utf-8").splitlines())
            self.assertLess(lines, 700, f"{path.relative_to(STATIC)}: {lines} строк")

    def test_core_does_not_depend_on_screens(self):
        core = (STATIC / "js" / "core.js").read_text(encoding="utf-8")
        self.assertEqual(IMPORT_RE.findall(core), [], "ядро должно быть независимым от экранов")

    def test_imports_resolve_to_exports(self):
        exported = {}
        for path in MODULES:
            exported[path.resolve()] = set(EXPORT_RE.findall(path.read_text(encoding="utf-8")))
        for path in MODULES:
            text = path.read_text(encoding="utf-8")
            for names, spec in IMPORT_RE.findall(text):
                target = (path.parent / urlsplit(spec).path).resolve()
                self.assertTrue(target.exists(), f"{path.name}: нет файла {spec}")
                imported = {name.strip().split(" as ")[0] for name in names.split(",") if name.strip()}
                missing = imported - exported[target]
                self.assertEqual(missing, set(), f"{path.name}: {spec} не экспортирует {sorted(missing)}")


    def test_no_call_without_declaration_or_import(self):
        """Каждый вызов вида `foo(...)` объявлен в модуле или импортирован из другого."""
        problems = []
        for path in MODULES:
            raw = path.read_text(encoding="utf-8")
            declared: set[str] = set()
            for names, _spec in IMPORT_RE.findall(raw):
                declared.update(name.strip().split(" as ")[-1].strip() for name in names.split(",") if name.strip())
            code = strip_js(raw)
            for pattern in DECLARATION_PATTERNS:
                declared.update(pattern.findall(code))
            for pattern in PARAM_LISTS:
                for group in pattern.findall(code):
                    declared.update(IDENT.findall(group))
            for call in dict.fromkeys(CALL.findall(code)):
                if call in JS_KEYWORDS or call in JS_GLOBALS or call in declared:
                    continue
                problems.append(f"{path.name}: {call}()")
        self.assertEqual(problems, [], "вызовы без объявления/импорта: " + ", ".join(problems))

    def test_no_duplicate_exports(self):
        for path in MODULES:
            names = EXPORT_RE.findall(path.read_text(encoding="utf-8"))
            self.assertEqual(len(names), len(set(names)), f"{path.name}: дубли экспорта")


@unittest.skipUnless(shutil.which("node"), "Node.js недоступен")
class ModuleLoadTests(unittest.TestCase):
    def test_modules_load_and_wire_events_in_node(self):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / "smoke.mjs"
            script.write_text(SMOKE_SCRIPT, encoding="utf-8")
            result = subprocess.run(
                ["node", str(script), str(STATIC), json.dumps(EXPECTED_SCREENS)],
                capture_output=True, text=True, timeout=120, check=False)
            self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
            self.assertIn("mini app modules: OK", result.stdout)

    def test_termux_controls_and_immediate_snapshot(self):
        script_body = RENDER_SCRIPT.split("const screens = JSON.parse")[0] + r"""
const node = id => document.getElementById(id);
const calls = [];
const ops = await import(`${base}/js/screens/operations.js?v=203`);
const analytics = await import(`${base}/js/screens/analytics.js?v=203`);
const items = await import(`${base}/js/screens/items.js?v=203`);
const dashboard = core.state.bootstrap.dashboard;
dashboard.features = ["relist_expired", "excel_import_listing"];
dashboard.analytics_snapshot = {views: 812, deals: null, items: 4, collected_at: "2026-12-01T00:00:00Z"};
const options = ["EU", "Asia"].map(id => ({id, field:"region", label:id, group:"Регион", type:"SELECTOR"}));
globalThis.fetch = async (path, opts) => {
  if (opts.method === "POST") calls.push([path, JSON.parse(opts.body)]);
  const data = path.includes("/options?") ? {items:options} : path.includes("/obtaining?") ?
    {items:[{id:"method",name:"Method"}]} : path.includes("/relist/preview") ?
    {requested_limit:3, limit:1, found:1, items:[]} : {items:[]};
  return {ok:true, json:async () => data};
};
for (const id of ["listing-category","listing-obtaining","listing-template","relist-limit"]) {
  node(id).addEventListener = (event, fn) => {node(id)[event] = fn;};
}
ops.renderOperations();
node("relist-box").isConnected = true;
node("relist-limit").reportValidity = () => true;
node("relist-limit").value = "3";
await ops.loadRelistPreview();
if (calls[0][1].limit !== 3 || dashboard.relist_limit !== 3) throw Error("limit");
node("relist-limit").input();
if (core.state.relistPreview) throw Error("stale confirmation");
items.renderItems();
node("listing-game").value = "game";
node("listing-upload-mode").value = "create";
node("listing-category").value = "cat";
const region = {value:"", addEventListener(event, fn) {this.change = fn;}};
node("listing-option-fields").querySelectorAll = query => query.includes("select") ? [region] : [];
await node("listing-category").change();
if (!node("listing-option-fields").innerHTML.includes("Asia")) throw Error("options");
node("listing-obtaining").value = "method";
await node("listing-obtaining").change();
if (!node("listing-template").disabled) throw Error("missing region");
region.value = "EU";
region.change();
if (node("listing-template").disabled) throw Error("blocked export");
await node("listing-template").click();
if (!calls.some(([url,b]) => url.endsWith("template-ticket") && b.option_ids[0] === "EU")) throw Error("ticket");
analytics.renderAnalytics();
if (!core.view.innerHTML.includes("812") || !core.view.innerHTML.includes("Локальный снимок")) throw Error("preview");
process.exit(0);
"""
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / "termux.mjs"
            script.write_text(script_body, encoding="utf-8")
            result = subprocess.run(["node", str(script), str(STATIC)], capture_output=True,
                                    text=True, timeout=15, check=False)
            self.assertEqual(result.returncode, 0, result.stderr or result.stdout)

    def test_individual_reply_and_control_status(self):
        script_body = RENDER_SCRIPT.split("const screens = JSON.parse")[0] + r"""
const crm = await import(`${base}/js/screens/crm.js?v=203`);
const ops = await import(`${base}/js/screens/operations.js?v=203`);
const box = el();
ops.renderControlCenter(box, {snapshot:{connection_status:"🟡 ожидает подключения"}});
if (box.innerHTML.includes("Требует внимания")) throw Error("pending marked broken");
ops.renderControlCenter(box, {snapshot_available:false, warnings:["нет данных"]});
if (!box.innerHTML.includes("нет данных") || box.innerHTML.includes("не обнаружено")) throw Error("false resolution");
ops.renderControlCenter(box, {snapshot:{connection_status:"🟢 активно", delivery_attention:1}});
if (!box.innerHTML.includes("Требует внимания")) throw Error("missing alert");
const controls = {};
box.querySelector = key => controls[key] ??= {...el(), addEventListener(event, fn) {this[event] = fn;}};
const sent = [];
globalThis.fetch = async (path, opts) => {
  if (opts.method === "POST") {
    sent.push([path, JSON.parse(opts.body)]);
    throw Error("offline");
  }
  return {ok:true, json:async () => ({chat_id:"selected", texting_allowed:true,
    messages:[{buyer:true, text:"<hi>"}], history:[{item_name:"Steam 500 RUB", status:"SENT", occurred_at:"2026-12-01T00:00:00Z"}]})};
};
core.state.selectedChat = "previous";
await crm.openBuyerConversation(box, "buyer", 1);
if (!box.innerHTML.includes("&lt;hi&gt;")) throw Error("history");
const field = controls["textarea"];
box.querySelector("[data-draft-kind]").value = "receipt";
box.querySelector("[data-draft-order]").value = "0";
field.value = "";
controls["[data-insert-draft]"].click();
if (!field.value.includes("Steam 500 RUB") || !controls["[data-confirm]"].hidden || sent.length) throw Error("draft insert sent or missing context");
field.value = "Не заменять";
controls["[data-insert-draft]"].click();
if (field.value !== "Не заменять" || sent.length) throw Error("existing draft overwritten");
field.value = "Первый";
controls["[data-preview]"].click();
field.value = "Второй";
field.input();
if (!controls["[data-confirm]"].hidden || sent.length) throw Error("stale confirmation");
controls["[data-preview]"].click();
await controls["[data-confirm]"].click();
if (sent.length !== 1 || sent[0][0] !== "/api/chats/selected/messages" || sent[0][1].buyer_id !== "buyer"
    || sent[0][1].text !== "Второй" || !sent[0][1].confirm || field.value !== "Второй") throw Error("recipient or draft");
"""
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / "reply.mjs"
            script.write_text(script_body, encoding="utf-8")
            result = subprocess.run(["node", str(script), str(STATIC)], capture_output=True,
                                    text=True, timeout=15, check=False)
            self.assertEqual(result.returncode, 0, result.stderr or result.stdout)

    def test_local_changes_require_explicit_confirmation(self):
        script_body = RENDER_SCRIPT.split("const screens = JSON.parse")[0] + r"""
const items = await import(`${base}/js/screens/items.js?v=203`);
const competitors = await import(`${base}/js/screens/competitors.js?v=203`);
const node = id => document.getElementById(id);
const calls = [];
const own = {id: "own", name: "<own>", price: 10};
const competitor = {id: "123456abcdef", name: "Other", price: 9};
const replies = {
  "/api/items/costs/preview": {items: [{...own, old_cost: null, cost_price: 0}], confirmation_token: "cost"},
  "/api/items/costs/confirm": {saved: 1},
  "/api/competitors/link/preview": {own, competitor, confirmation_token: "pair"},
  "/api/competitors/link/confirm": {saved: true},
};
globalThis.fetch = async (path, opts) => {
  if (opts.method === "POST") calls.push([path, JSON.parse(opts.body)]);
  return {ok: true, json: async () => replies[path] || {items: []}};
};
for (const id of ["cost-apply", "link-confirm"]) {
  node(id).addEventListener = (event, callback) => { node(id).press = callback; };
}
core.state.selectedItemIds.add("own");
node("cost-common").value = "0";
await items.previewCosts(false);
if (calls.length !== 1 || calls[0][1].items[0].cost_price !== "0" ||
    !node("cost-result").innerHTML.includes("Не задана")) throw Error("selection");
node("cost-file").files = [{size: 15, text: async () => "own;0\nsecond\t3,45"}];
await items.previewCosts(true);
if (calls.length !== 2 || calls[1][1].items[1].cost_price !== "3,45") throw Error("import");
await node("cost-apply").press();
if (calls[2][1].confirmation_token !== "cost") throw Error("cost confirmation");
document.querySelector = () => ({value: own.id});
node("link-ref").value = competitor.id;
await competitors.previewSingleLink();
const html = node("link-result").innerHTML;
if (calls.length !== 4 || !html.includes("&lt;own&gt;") || !html.includes(competitor.id)) throw Error("pair");
await node("link-confirm").press();
if (calls.length !== 5 || calls[4][1].confirmation_token !== "pair") throw Error("link confirmation");
"""
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / "local-changes.mjs"
            script.write_text(script_body, encoding="utf-8")
            result = subprocess.run(["node", str(script), str(STATIC)], capture_output=True,
                                    text=True, timeout=15, check=False)
            self.assertEqual(result.returncode, 0, result.stderr or result.stdout)

    def test_wallet_local_days_cursor_cycles_limit_and_product_images(self):
        script_body = RENDER_SCRIPT.split("const screens = JSON.parse")[0] + r"""
process.env.TZ = "America/New_York";
const wallet = await import(`${base}/js/screens/wallet.js?v=203`);
const now = new Date("2026-03-12T16:00:00Z");
for (const [days, start] of [[7, "2026-03-06"], [30, "2026-02-11"], [90, "2025-12-13"]]) {
  const boundary = new Date(start + "T05:00:00Z");
  const rows = [boundary.toISOString(), new Date(+boundary - 1).toISOString(), "bad", null,
                new Date(+now + 1).toISOString()].map(created_at => ({created_at}));
  const result = wallet.walletPeriod(rows, days, now);
  if (result.length !== 1 || result[0] !== rows[0] || wallet.walletPeriod(rows, 0).length !== 5) throw Error(days);
}
const row = {id: "one", direction: "IN", value: "5", status: "CONFIRMED", fee: "1"};
let calls = 0;
globalThis.fetch = async path => {
  const cursor = [null, "A", "B"][calls];
  if (path !== "/api/seller/transactions" + (cursor ? "?cursor=" + cursor : "")) throw Error(path);
  const end_cursor = ["A", "B", "A"][calls++];
  return {ok: true, json: async () => ({items: [row, {...row, id: String(calls), status: "FAILED"}],
    has_next: true, end_cursor})};
};
for (let i = 0; i < 4; i++) await wallet.loadSellerTransactions(i > 0);
const totals = wallet.walletSummary(core.state.sellerTransactions);
if (calls !== 3 || totals.inflow !== 5 || totals.fees !== 1 || core.state.sellerTransactionsHasNext ||
    !document.getElementById("seller-transactions-content").innerHTML.includes("История неполная")) throw Error("cycle");
calls = 0;
globalThis.fetch = async () => ({ok: true, json: async () => ({
  items: [{...row, id: String(++calls)}], has_next: true, end_cursor: String(calls)})});
for (let i = 0; i < 12; i++) await wallet.loadSellerTransactions(i > 0);
if (calls !== 10 || core.state.sellerTransactionsHasNext) throw Error("limit");
calls = 0;
globalThis.fetch = async () => ({ok: true, json: async () => {
  const n = ++calls;
  return {items:[{...row,id:"auto-"+n}],has_next:n<3,end_cursor:n<3?String(n):null,total:3};
}});
await wallet.loadWalletHistory();
if (calls !== 3 || core.state.sellerTransactions.length !== 3 || core.state.walletAutoLoading ||
    core.state.sellerTransactionsHasNext) throw Error("automatic history pagination");
core.state.items = ["https://cdn.playerok.com/item.jpg", "https://playerok.com.evil.org/x", null]
  .map((photo_url, i) => ({id: String(i), name: "Товар", photo_url}));
(await import(`${base}/js/screens/items.js?v=203`)).paintItems();
const html = document.getElementById("items-results").innerHTML;
if ((html.match(/data-item-photo/g) || []).length !== 1 || html.includes("evil.org") ||
    !html.includes("https://cdn.playerok.com/item.jpg")) throw Error("photo");
"""
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / "wallet.mjs"
            script.write_text(script_body, encoding="utf-8")
            result = subprocess.run(["node", str(script), str(STATIC)], capture_output=True,
                                    text=True, timeout=15, check=False)
            self.assertEqual(result.returncode, 0, result.stderr or result.stdout)

    def test_populated_screens(self):
        script_body = RENDER_SCRIPT.split("const screens = JSON.parse")[0] + r"""
const responses = {
  "/api/seller/reviews": { items: [{ id: "r", text: "Отлично", rating: 5 }] },
  "/api/seller/transactions": { items: [{ id: "t", direction: "IN", operation: "SELL", status: "CONFIRMED", value: "3" }] },
  "/api/seller/account": { account: { username: "Shop", phone_linked: true } },
  "/api/buyers": { items: [{ buyer_id: "buyer-42", tags: ["vip"] }], total: 1 },
  "/api/delivery": { templates: [{ item_id: "old", label: "Товар old" }] },
  "/api/analytics/jobs": { job_id: "a" },
  "/api/jobs/a": { status: "succeeded", result: { all_time: {}, items_count: 2,
    conversion_sample: { count: 1, percent: 0.25 }, top_items: [{ name: "A", conversion_percent: 0.25 }] } },
};
globalThis.fetch = async path => ({ok: true, json: async () => responses[path.split("?")[0]] || {}});
for (const [screen, fn, id, words] of [
  ["account", "loadSellerAccount", "seller-account-state", ["Shop", "номер скрыт", "не передаёт сам номер", "Неизвестно"]],
  ["wallet", "loadSellerTransactions", "seller-transactions-content", ["Продажа"]],
  ["wallet", "loadSellerReviews", "seller-reviews-content", ["Отлично"]],
  ["crm", "loadBuyerCRM", "crm-content", ["buyer-42"]],
  ["delivery", "loadDelivery", "delivery-templates", ["Товар old"]],
  ["analytics", "loadAnalytics", "analytics-results", ["Сделок/100 просмотров 0,25", "по 1 из 2", "FAILED"]],
]) {
  await (await import(`${base}/js/screens/${screen}.js?v=203`))[fn]();
  const html = document.getElementById(id).innerHTML;
  if (!words.every(word => html.includes(word))) throw Error(id + ": " + html.slice(0, 300));
}
"""
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / "populated.mjs"
            script.write_text(script_body, encoding="utf-8")
            result = subprocess.run(["node", str(script), str(STATIC)], capture_output=True,
                                    text=True, timeout=15, check=False)
            self.assertEqual(result.returncode, 0, result.stderr or result.stdout)

    @unittest.skipUnless(shutil.which("node"), "Node.js required")
    def test_every_screen_renders_on_a_dom_stub(self):
        """Сценарий P2-10: каждый экран отрисовывается на заглушке DOM без ссылочных ошибок."""
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / "render.mjs"
            script.write_text(RENDER_SCRIPT, encoding="utf-8")
            result = subprocess.run(
                ["node", str(script), str(STATIC), json.dumps(EXPECTED_SCREENS)],
                capture_output=True, text=True, timeout=120, check=False)
            self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
            self.assertIn("mini app screens render: OK", result.stdout)



if __name__ == "__main__":
    unittest.main()
