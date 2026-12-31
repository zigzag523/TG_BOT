import assert from "node:assert/strict";
import { test } from "node:test";

let nodes = new Map();
class Element extends EventTarget {
  constructor(id) {
    super(); this.id=id; this.isConnected=true; this.value=""; this.style={}; this.dataset={};
    this._html=""; this._text=""; this.classList={add(){},remove(){},toggle(){},contains(){return false;}};
  }
  set innerHTML(value) {
    this._html=String(value); this._text="";
    if (this.id === "view") {
      for (const [id,node] of nodes) if (id !== "view" && id !== "toast") {
        node.isConnected=false; nodes.delete(id);
      }
      for (const m of this._html.matchAll(/id="([^"]+)"/g)) nodes.set(m[1],new Element(m[1]));
    }
  }
  get innerHTML(){return this._html;}
  set textContent(value){this._text=String(value);this._html="";}
  get textContent(){return this._text;}
  querySelector(selector){return selector.startsWith("#") ? nodes.get(selector.slice(1)) || null : null;}
  querySelectorAll(){return [];}
  setAttribute(){} removeAttribute(){} focus(){}
}
const root=new Element("view");
nodes.set("view",root);nodes.set("toast",new Element("toast"));
const el=id=>nodes.get(id)||null;
globalThis.document={body:new Element("body"),documentElement:new Element("html"),getElementById:el,
  querySelectorAll:()=>[],querySelector:()=>null,addEventListener(){},createElement:()=>new Element("created")};
globalThis.window={Telegram:{WebApp:{initData:"signed-fixture",ready(){},expand(){},setHeaderColor(){},setBackgroundColor(){}}},
  localStorage:{getItem(){return null;},setItem(){throw Error("no persistent cache");}},setTimeout,clearTimeout,
  matchMedia:()=>({matches:false}),scrollTo(){}};
let calls=[], pending=[];
globalThis.fetch=(path,opts)=>{
  calls.push({path,opts});
  if(path.startsWith("/api/seller-tools/business-risks?")) return new Promise(resolve=>pending.push({path,resolve}));
  return Promise.resolve({ok:false,status:403,json:async()=>({message:"fixture denied"})});
};
const core=await import("../../bot/miniapp/static/js/core.js?v=202");
const {renderTools}=await import("../../bot/miniapp/static/js/screens/tools.js?v=203");
const {renderBusinessRisks}=await import("../../bot/miniapp/static/js/business-risk.js?v=203");
const tick=()=>new Promise(resolve=>setImmediate(resolve));
const fixture=(cid=1,available=true)=>({dashboard:{features:["sales_stats","profit","auto_delivery"],
  connections:[{id:cid,active:true,status:"active"}],business_risks_available:available}});
const response=(cid=1)=>({version:1,connection_id:cid,read_only:true,coverage:"local_observations_only",
  currency:"RUB",as_of:"2026-12-01T00:00:00Z",period_start:"2026-11-01T00:00:00Z",period_end:"2026-12-01T00:00:00Z",
  financial:{status:"observed",observed_sales:3,known_contribution_count:2,unknown_contribution_count:1,
    negative_count:1,known_loss:10,group_count:1,truncated:false,groups:[{item_id:"<script>sku",negative_count:1,
      known_loss:10,last_sale_at:"2026-11-30T00:00:00Z"}]},
  inventory:{status:"observed",groups:[{item_id:"<b>pool",observed_paid:2,verified_available:0}],truncated:false}});
async function select(data){calls=[];core.applyBootstrap(data);renderTools();await tick();}
const click=()=>{assert.ok(el("business-risk-read"));el("business-risk-read").dispatchEvent(new Event("click"));};
async function reply(cid,data){const path="/api/seller-tools/business-risks?connection_id="+cid;
  const index=pending.findIndex(row=>row.path===path);assert.notEqual(index,-1);
  pending.splice(index,1)[0].resolve({ok:true,status:200,json:async()=>data});await tick();}

test("actual Tools entry has no automatic risk request; local evidence is manual and non-actionable",async()=>{
  await select(fixture());
  assert.ok(el("business-risk-read"));
  assert.equal(calls.filter(row=>row.path.includes("business-risks")).length,0);
  click();
  const request=calls.at(-1);
  assert.equal(request.path,"/api/seller-tools/business-risks?connection_id=1");
  assert.equal(request.opts.method,"GET");
  const count=calls.length;
  await reply(1,response());
  const html=el("business-risk-result").innerHTML;
  assert.match(html,/Отрицательн.*вклад/);
  assert.match(html,/10 ₽/);
  assert.match(html,/неизвестен по 1/);
  assert.match(html,/&lt;script&gt;sku/);
  assert.match(html,/&lt;b&gt;pool/);
  assert.match(html,/не доказательство отсутствия выдачи/);
  assert.doesNotMatch(html,/<script>|<button|data-connection-switch/);
  assert.equal(calls.length,count);
  assert.equal(core.state.bootstrap.dashboard.connections[0].id,1);
});

test("switch discards old response; hidden, unknown and zero do not imply healthy",async()=>{
  await select(fixture(1));click();
  const old=el("business-risk-result");
  await select(fixture(2));click();
  await reply(2,{...response(2),financial:{status:"observed",observed_sales:4,known_contribution_count:0,
    unknown_contribution_count:4,negative_count:null,groups:[]},inventory:{status:"unverified_history",groups:[]}});
  const html=el("business-risk-result").innerHTML;
  assert.match(html,/Недостаточно известного вклада/);
  assert.match(html,/История склада не подтверждена/);
  await reply(1,response(1));
  assert.equal(old.isConnected,false);
  assert.equal(el("business-risk-result").innerHTML,html);
  await select(fixture(2,false));
  assert.equal(el("business-risk-read"),null);
  assert.equal(calls.filter(row=>row.path.includes("business-risks")).length,0);
  const noLoss=renderBusinessRisks({...response(),financial:{status:"observed",observed_sales:1,
    known_contribution_count:1,unknown_contribution_count:0,negative_count:0,groups:[]},inventory:{status:"observed",groups:[]}});
  assert.match(noLoss,/не исключает другие потери/);
  assert.match(noLoss,/не доказательство отсутствия/);
});
