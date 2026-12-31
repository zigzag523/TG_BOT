import assert from "node:assert/strict";
import { test } from "node:test";
globalThis.document={getElementById:()=>null};
globalThis.window={Telegram:{WebApp:{initData:"fixture"}},localStorage:{getItem(){return null;}}};
const {renderFunnel}=await import("../../bot/miniapp/static/js/screens/home.js");
test("partial funnel uses only same-row paired coverage, not unmatched sums or local sales",()=>{
  const snapshot={items:12,views:null,deals:null,views_known_count:9,views_observed_sum:300,
    deals_known_count:8,deals_observed_sum:9,paired_known_count:8,paired_views_sum:170,paired_deals_sum:9};
  const html=renderFunnel(snapshot,{confirmed_count:27},"done");
  assert.match(html,/По 8 из 12 карточек с обоими счётчиками: 170 просмотров · 9 сделок/);
  assert.match(html,/Сделок\/100 просмотров в этой выборке: 5,29/);
  assert.match(html,/Это не итог каталога/);
  assert.doesNotMatch(renderFunnel({...snapshot,paired_known_count:0}),/в этой выборке/);
});
