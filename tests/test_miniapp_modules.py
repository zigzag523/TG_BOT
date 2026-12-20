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

STATIC = Path(__file__).resolve().parents[1] / "bot" / "miniapp" / "static"
ENTRY = STATIC / "app.js"
MODULES = sorted(STATIC.rglob("*.js"))

IMPORT_RE = re.compile(r"^import\s*\{([^}]*)\}\s*from\s*[\"']([^\"']+)[\"'];", re.M)
EXPORT_RE = re.compile(r"^export\s+(?:async\s+)?(?:function|class|const|let|var)\s+([A-Za-z_$][\w$]*)", re.M)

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
  querySelector() { return null; }, querySelectorAll() { return []; },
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
const core = await import(`${base}/js/core.js`);
if (core.state.active !== "home") throw new Error("state.active != home");
if (core.esc("<x>") !== "&lt;x&gt;") throw new Error("esc сломан");
const expectedMoney = `${new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 2 }).format(1234.5)} ₽`;
if (core.money(1234.5) !== expectedMoney) throw new Error("money сломан");

const screens = JSON.parse(process.argv[3]);
for (const [name, fn] of Object.entries(screens)) {
  const mod = await import(`${base}/js/screens/${name}.js`);
  if (typeof mod[fn] !== "function") throw new Error(`${name}: нет ${fn}`);
}
await import(`${base}/app.js`);
if (!listeners.some(([type]) => type === "keydown")) throw new Error("обвязка событий не выполнена");
console.log("mini app modules: OK");
"""


class ModuleLayoutTests(unittest.TestCase):
    def test_entry_point_is_small_and_uses_the_module_loader(self):
        html = (STATIC / "index.html").read_text(encoding="utf-8")
        self.assertIn('type="module" src="/static/app.js?v=138"', html)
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
                target = (path.parent / spec).resolve()
                self.assertTrue(target.exists(), f"{path.name}: нет файла {spec}")
                imported = {name.strip().split(" as ")[0] for name in names.split(",") if name.strip()}
                missing = imported - exported[target]
                self.assertEqual(missing, set(), f"{path.name}: {spec} не экспортирует {sorted(missing)}")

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


if __name__ == "__main__":
    unittest.main()
