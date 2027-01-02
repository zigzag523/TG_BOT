import assert from "node:assert/strict";
import {test} from "node:test";
import {bindReviewQuality, renderReviewQuality} from "../../bot/miniapp/static/js/review-quality.js";
const esc = value => String(value ?? "").replace(/[&<>]/g, x => ({"&":"&amp;","<":"&lt;",">":"&gt;"}[x]));
const number = value => String(value);
const fixtureData = (cid=1) => ({connection_id:cid, min_sample:5, truncated:false, unknown_date:2,
  outside_period:1, excluded_status:3, periods:[{start:"2026-10-02T00:00:00Z",end:"2026-11-01T00:00:00Z",
  approved_observed:1, eligible:1, low_count:0, average_rating:null, low_share:null, unlinked:0, invalid_rating:0}]});
class Element extends EventTarget {
  constructor() {super(); this.isConnected=true;}
  set textContent(v) {this.text=v; this.html="";}
  get textContent() {return this.text;}
  set innerHTML(v) {this.html=v; this.text="";}
  get innerHTML() {return this.html;}
  click() {this.dispatchEvent(new Event("click"));}
}
const flush = () => new Promise(resolve => setImmediate(resolve));

test("unknown sparse sample and explicit incomplete observation do not imply zero reputation", () => {
  const markup = renderReviewQuality(fixtureData(), {esc, number});
  assert.match(markup, /Неполная локальная история/);
  assert.match(markup, /Средняя: н\/д; доля ниже 3: н\/д/);
  assert.match(markup, /2026-10-02 — 2026-11-01/);
  assert.match(markup, /не отсутствие отзывов/);
  assert.match(renderReviewQuality({truncated:true}, {esc,number}), /Сравнение неизвестно/);
});

test("only explicit local read of current store, stale and wrong-store replies ignored", async () => {
  const button = new Element(), output = new Element();
  const root = {querySelector: selector => selector === "#review-quality-read" ? button : output};
  let cid=1, revision=0;
  const calls=[];
  bindReviewQuality(root, {api:(path, opts)=>new Promise(resolve=>calls.push({path,opts,resolve})),
    beginRead:()=>{const stamp=++revision;return()=>stamp===revision && output.isConnected;},
    getConnectionId:()=>cid,esc,number});
  assert.equal(calls.length,0);
  button.click();
  assert.equal(calls[0].path,"/api/seller/review-quality?connection_id=1");
  assert.equal(calls[0].opts,undefined);
  cid=2;
  calls[0].resolve(fixtureData(1)); await flush();
  assert.equal(output.innerHTML,"");
  button.click();
  calls[1].resolve(fixtureData(1)); await flush();
  assert.equal(output.innerHTML,"");
  button.click();
  calls[2].resolve(fixtureData(2)); await flush();
  assert.match(output.innerHTML,/Неполная локальная история/);
});
