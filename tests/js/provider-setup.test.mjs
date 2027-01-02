import assert from "node:assert/strict";
import { test } from "node:test";
globalThis.document = { getElementById: () => ({}) };
globalThis.window = { Telegram: { WebApp: { initData: "mock" } },
  localStorage: { getItem: () => null, setItem() {} }, setTimeout, clearTimeout };
const { state } = await import("../../bot/miniapp/static/js/core.js?v=266");
const { partnerControls, partnerSetupStatus, bindPartners, mountPartnerControls, providerRefreshGuidance } = await import("../../bot/miniapp/static/js/screens/partner_controls.js?v=266");
test("supplier setup distinguishes stored credentials, unverified catalog, stale snapshot and success", async () => {
  const now = Date.now();
  const game = "PUBG Mobile";
  const data = { shop: "17", game, partners: { ogpixelpay: "OGPixelPay" },
    stats: { OGPixelPay: { connected: false } } };
  assert.match(partnerControls(data), /ogpixelpay\.com\/partners\/wholesale\/docs/);
  assert.match(partnerControls(data), /Сохранить и проверить каталог/);
  assert.match(partnerSetupStatus({ connected: true }, game, now), /не проверен/);
  const good = { connected: true, loaded: true, sync_status: "ok", snapshot_game: game,
    last_success_at: new Date(now).toISOString(), candidates: 2 };
  assert.match(partnerSetupStatus(good, game, now), /2 предложений/);
  assert.match(partnerSetupStatus({ ...good, snapshot_game: "Roblox" }, game, now), /другой игры/);
  assert.match(partnerSetupStatus({ ...good, sync_status: "error" }, game, now), /старый снимок/);
  assert.match(partnerSetupStatus({ ...good, last_success_at: new Date(now - 3600000).toISOString() }, game, now), /устарел/);
  state.providerComparisonData = data;
  const input = { value: "synthetic-test-key" }, status = {};
  let handler, reloaded = 0, requests = [];
  const row = { dataset: { partner: "ogpixelpay" }, isConnected: true,
    querySelector: sel => sel === "input" ? input : sel === "[role=status]" ? status : null,
    addEventListener(_event, cb) { handler = cb; }, closest: () => ({}) };
  const box = { querySelectorAll: () => [row], querySelector: () => row };
  globalThis.fetch = async (_url, options) => {
    const body = JSON.parse(options.body);
    requests.push(body);
    if (body.action === "connect") return { ok: true, json: async () => ({ connected: true }) };
    return { ok: false, status: 400, json: async () => ({ error: "catalog_unavailable" }) };
  };
  bindPartners(box, data, async () => { reloaded++; });
  await handler({ target: { dataset: { action: "connect" } } });
  assert.equal(requests.length, 2);
  assert.equal(requests[0].token, "synthetic-test-key");
  assert.deepEqual(requests[1], { action: "refresh", provider: "ogpixelpay", game, shop: "17" });
  assert.equal(input.value, "");
  assert.match(status.textContent, /Ключ сохранён/);
  assert.equal(reloaded, 1);
});

test("GamesDrop country is optional, owner-only and passed to refresh", async () => {
  const { activationLabel } = await import("../../bot/miniapp/static/js/screens/partner_controls.js?v=266");
  const data = { shop: "17", game: "PUBG Mobile", partners: { gamesdrop: "GamesDrop" },
    gamesdrop_country_supported: true, stats: { GamesDrop: { connected: true, activation_country: "DE" } } };
  assert.match(partnerControls(data), /data-country[^>]+value="DE"/);
  assert.doesNotMatch(partnerControls({ ...data, gamesdrop_country_supported: false }), /data-country/);
  assert.match(activationLabel({ activation_country: "DE", country_compatibility: "blocked" }), /DE: заблокирована/);
  assert.equal(activationLabel({ country_compatibility: "allowed" }), "");
  state.providerComparisonData = data;
  const country = { value: "us" }, status = {};
  let handler, requests = [];
  const row = { dataset: { partner: "gamesdrop" }, isConnected: true,
    querySelector: sel => sel === "[data-country]" ? country : sel === "[role=status]" ? status : null,
    addEventListener(_event, cb) { handler = cb; }, closest: () => ({}) };
  const box = { querySelectorAll: () => [row], querySelector: () => row };
  globalThis.fetch = async (_url, options) => {
    requests.push(JSON.parse(options.body));
    return { ok: true, json: async () => ({ count: 1 }) };
  };
  bindPartners(box, data, async () => {});
  await handler({ target: { dataset: { action: "refresh" } } });
  assert.equal(requests[0].country_code, "US");
  country.value = "";
  await handler({ target: { dataset: { action: "refresh" } } });
  assert.equal(requests[1].country_code, "");
  country.value = "USA";
  await handler({ target: { dataset: { action: "refresh" } } });
  assert.equal(requests.length, 2);
});

test("failed save retains the unsaved credential, explicit disconnect requires confirmation", async () => {
  const data = {shop:"17",game:"PUBG Mobile",partners:{ogpixelpay:"OGPixelPay"},stats:{OGPixelPay:{connected:false}}};
  const input={value:"synthetic-key-keep"}, status={};
  let handler, calls=0;
  const row={dataset:{partner:"ogpixelpay"},isConnected:true,querySelector:sel=>sel==="input"?input:sel==="[role=status]"?status:null,addEventListener(_event,cb){handler=cb;}};
  const box={querySelectorAll:()=>[row]};
  globalThis.fetch=async()=>{calls++;return {ok:false,status:400,json:async()=>({error:"format_invalid"})};};
  bindPartners(box,data,async()=>{});
  await handler({target:{dataset:{action:"connect"}}});
  assert.equal(input.value,"synthetic-key-keep");
  assert.equal(calls,1);
  window.confirm=()=>false;
  await handler({target:{dataset:{action:"disconnect"}}});
  assert.equal(calls,1);
});

test("Topix origin normalizes DNS host and trailing slash but rejects paths or webhook secrets",async()=>{
  const {normalizeTopixOrigin}=await import("../../bot/miniapp/static/js/screens/partner_controls.js?v=266");
  assert.equal(normalizeTopixOrigin("https://playnex821.dpdns.org/"),"https://playnex821.dpdns.org");
  assert.equal(normalizeTopixOrigin("playnex821.dpdns.org"),"https://playnex821.dpdns.org");
  for(const bad of ["https://example.org/app","http://example.org","webhook-secret-123","https://example.org?x=1"]) assert.equal(normalizeTopixOrigin(bad),"");
  const data={shop:"17",game:"Roblox",partners:{topix:"Topix"},stats:{Topix:{connected:false}}};
  window.location={origin:"https://playnex821.dpdns.org"};
  assert.match(partnerControls(data),/value="https:\/\/playnex821\.dpdns\.org"/);
  delete window.location;
});

test("same-shop remount during pending save never restores or resends the saved key", async () => {
  const data={shop:"17",game:"Roblox",partners:{ogpixelpay:"OGPixelPay"},stats:{OGPixelPay:{connected:false}}};
  state.providerComparisonData=data;
  const requests=[];
  let resolveSave, reloaded=0, row;
  function makeRow(){
    const input={value:""}, status={};
    return {input,status,open:false,isConnected:true,dataset:{partner:"ogpixelpay"},
      querySelector(sel){return sel==="input"||sel.startsWith('input[type="password"]')?input:sel==="[role=status]"?status:null;},
      addEventListener(_, cb){this.click=cb;}};
  }
  const box={set innerHTML(_html){if(row)row.isConnected=false;row=makeRow();},
    querySelectorAll(){return row?[row]:[];}};
  globalThis.fetch=async(_url,opts)=>{
    const body=JSON.parse(opts.body);requests.push(body);
    if(body.action==="connect")return new Promise(done=>{resolveSave=()=>done({ok:true,json:async()=>({connected:true})});});
    return {ok:true,json:async()=>({})};
  };
  const reload=async()=>{reloaded++;};
  mountPartnerControls(box,data,reload);
  row.input.value="synthetic-key-only";
  const click=()=>row.click({target:{dataset:{action:"connect"}}});
  const save=click();
  const newer={...data};
  state.providerComparisonData=newer;
  mountPartnerControls(box,newer,reload);
  assert.equal(row.dataset.busy,"1");
  await click();
  resolveSave();
  await save;
  assert.equal(row.input.value,"");
  assert.deepEqual(requests.map(x=>x.action),["connect","refresh"]);
  assert.equal(reloaded,1);
  assert.equal(row.dataset.busy,undefined);
});

test("saved refresh reasons are fixed actionable guidance, never raw error or false readiness", () => {
  const game = "Roblox";
  const stats={connected:true,loaded:true,sync_status:"error",snapshot_game:game,
    last_success_at:new Date().toISOString(),last_error_code:"topix_forbidden"};
  const data={shop:"17",game,partners:{topix:"Topix"},stats:{Topix:stats}};
  const html=partnerControls(data);
  assert.match(html,/Ключ сохранён/);
  assert.match(html,/старый снимок/);
  assert.match(html,/Allowed origins, разрешённый IP сервера/);
  assert.match(html,/не подтверждает цену, наличие или баланс/);
  assert.doesNotMatch(html,/tag good|topix_forbidden/);
  for(const [code,pattern] of [
    ["provider_auth", /права чтения/], ["auth_failed", /разрешения аккаунта/],
    ["provider_forbidden", /ограничения аккаунта/], ["provider_rate_limited", /Подождите/],
    ["rate_limited", /Подождите/], ["provider_not_found", /категории/],
    ["provider_unavailable", /позже/], ["provider_secret_unavailable", /Не удаляйте/],
    ["network_error", /ответ/], ["invalid_response", /поддержку TG_BOT/],
    ["refresh_cancelled", /прервана/],
  ]) assert.match(providerRefreshGuidance(code), pattern);
  for(const code of [null, "Bearer secret-value", "x-api-key: private", "constructor", "<script>"]) {
    const markup=partnerControls({...data,stats:{Topix:{...stats,last_error_code:code}}});
    assert.match(markup,/Причина не подтверждена/);
    assert.doesNotMatch(markup,/secret-value|x-api-key|constructor|script/);
  }
  assert.doesNotMatch(partnerControls({...data,stats:{Topix:{...stats,sync_status:"ok",
    last_success_at:"2020-01-01T00:00:00Z"}}}),/tag good/);
});

test("failed refresh rereads saved diagnostics once without retrying supplier request or leaking error", async()=>{
  const data={shop:"17",game:"Roblox",partners:{topix:"Topix"},stats:{Topix:{connected:true}}};
  state.providerComparisonData=data;
  let handler, reloaded=0, requests=[];
  const status={};
  const row={dataset:{partner:"topix"},querySelector:sel=>sel==="[role=status]"?status:null,
    addEventListener(_event,cb){handler=cb;}};
  const box={querySelectorAll:()=>[row]};
  globalThis.fetch=async(_url,options)=>{
    requests.push(JSON.parse(options.body));
    return {ok:false,status:502,json:async()=>({error:"Bearer private-token"})};
  };
  bindPartners(box,data,async()=>{reloaded++;});
  await handler({target:{dataset:{action:"refresh"}}});
  assert.deepEqual(requests,[{action:"refresh",provider:"topix",game:"Roblox",shop:"17"}]);
  assert.equal(reloaded,1);
  assert.match(status.textContent,/сохранённого каталога/);
  assert.doesNotMatch(status.textContent,/private-token|Bearer/);
});
