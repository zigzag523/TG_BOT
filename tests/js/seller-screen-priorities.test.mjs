import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
const files = name => readFileSync(new URL("../../bot/miniapp/static/js/screens/"+name+".js", import.meta.url), "utf8");
function precedes(text, earlier, later) {
  const left=text.indexOf(earlier), right=text.indexOf(later);
  assert.ok(left >= 0 && right > left, earlier+" must precede "+later);
}
test("analytics prioritizes period finances and preserves sources before secondary catalog",()=>{
  const src=files("analytics");
  precedes(src,'id="finance-content"', 'id="analytics-advanced"');
  assert.match(src,/<details class="panel studio-other-actions" id="analytics-advanced"><summary class="section-title">Каталог, прогноз и подробная статистика/);
  assert.match(src,/id="refresh-analytics"/);
  assert.match(src,/Комиссия и выручка ещё не сверены/);
  assert.match(src,/id="sku-economics-load"/);
});
test("CRM prioritizes chat list, buyers and existing rules; optional cohort stays discoverable",()=>{
  const src=files("crm");
  precedes(src,'id="crm-chats-tab"','id="crm-buyers-tab"');
  precedes(src,'id="crm-content"','? multiStoreInboxCard');
  precedes(src,'id="buyer-cards"','id="buyer-cohorts-load"');
  precedes(src,'Правила (${number(rules.length)})','Новое правило автоответа');
  assert.match(src,/<details class="panel studio-card-details"><summary class="section-title">Повторные покупки/);
});
test("delivery attention and template management precede rare setup; safety stays present",()=>{
  const src=files("delivery");
  precedes(src,'id="delivery-attention"','id="delivery-templates"');
  precedes(src,'id="delivery-templates"','id="delivery-save"');
  assert.match(src,/<summary class="section-title">Новый шаблон выдачи/);
  assert.match(src,/id="delivery-stock-hold" role="status"/);
  precedes(src,'id="delivery-stock-hold"','id="delivery-stock-setup"');
  assert.match(src,/<details class="panel studio-card-details section-spaced" id="delivery-stock-setup">/);
  precedes(src,'id="delivery-stock-setup"','id="delivery-stock-import"');
  assert.match(src,/Выбор срока навсегда включает контроль/);
  assert.match(src,/window.confirm\("Удалить доступные позиции/);
});
test("account puts connection and notification controls ahead of optional management; alert diagnostics reopen",()=>{
  const src=files("account");
  const render=src.slice(src.indexOf("export function renderAccount()"),src.indexOf("export async function loadTeam()"));
  precedes(render,'id="seller-account-state"','id="notification-settings"');
  precedes(render,'id="notification-settings"','id="low-data-toggle"');
  assert.match(src,/connectionAttention = \["auth_failed", "error"\]/);
  assert.match(src,/connectionAttention \? diagnosticsPanel\(true\)/);
  assert.match(src,/bindLazyAccountPanel\("account-diagnostics-details", loadAccountDiagnostics\)/);
});
