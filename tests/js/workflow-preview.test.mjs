import assert from "node:assert/strict";
import {test} from "node:test";
import {mountWorkflowPreview, readWorkflowDraft, readWorkflowSample, renderWorkflowPreview}
  from "../../bot/miniapp/static/js/workflow-preview.js";

const esc = value => String(value ?? "").replace(/[&<>"']/g, ch => ({
  "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
}[ch]));
class Element extends EventTarget {
  constructor(value = "") {super(); this.value = value; this.disabled = false; this.isConnected = true;}
  set innerHTML(value) {this.html=String(value); this.text="";}
  get innerHTML() {return this.html || "";}
  set textContent(value) {this.text=String(value); this.html="";}
  get textContent() {return this.text || "";}
  click() {if (!this.disabled) this.dispatchEvent(new Event("click"));}
}
function fixture(connectionId=7) {
  const root = new Element(), values = {
    "workflow-trigger":"deal_paid","workflow-item-id":"sample-item","workflow-buyer-id":"",
    "workflow-min-price":"0","workflow-max-price":"50",
    "workflow-sample-direction":"OUT","workflow-sample-status":"PAID","workflow-sample-item":"sample-item",
    "workflow-sample-buyer":"","workflow-sample-price":"0","workflow-simulate":"","workflow-simulation-result":""
  };
  const nodes = new Map(Object.entries(values).map(([id,value])=>[`#${id}`,new Element(value)]));
  const inputs = new Map([[".workflow-delay",new Element("15")],[".workflow-message",new Element("{price}")]]);
  const actions=[{querySelector:key=>inputs.get(key)}];
  root.querySelector=key=>nodes.get(key);
  root.querySelectorAll=key=>{assert.equal(key,"#workflow-step-list .workflow-step");return actions;};
  const pending=[], calls=[];
  const api=(path,opts)=>new Promise(resolve=>{const req={path,opts,resolve};calls.push(req);pending.push(req);});
  let revision=0;
  const stamps = new WeakMap();
  const beginRead=node=>{const stamp={}; const rev=revision;stamps.set(node,stamp);return ()=>node.isConnected&&revision===rev&&stamps.get(node)===stamp;};
  const invalidate=mountWorkflowPreview(root,{api,beginRead,connectionId,esc});
  return {root,nodes,inputs,actions,calls,pending,invalidate,workspaceChange:()=>revision++,
    button:nodes.get("#workflow-simulate"), output:nodes.get("#workflow-simulation-result")};
}
const flush=()=>new Promise(resolve=>setImmediate(resolve));
const response=(cid=7)=>({connection_id:cid,mode:"synthetic",outcome:"matched",projected_notifications:1,
  reasons:["Пример"],warnings:["Только пример"],steps:[{number:1,after_minutes:15,message:"<img onerror=evil>"}]});

test("draft preview sends only signed API wrapper's preview path with pinned connection and explicit zero",async()=>{
  const f=fixture();
  assert.deepEqual(readWorkflowDraft(f.root),{trigger:"deal_paid",item_id:"sample-item",buyer_id:"",
    min_price:0,max_price:50,actions:[{type:"notify_owner",delay_minutes:15,message:"{price}"}]});
  assert.equal(readWorkflowSample(f.root).price,"0");
  f.button.click();
  assert.equal(f.calls.length,1);
  assert.equal(f.calls[0].path,"/api/automations/workflow-preview");
  assert.equal(f.calls[0].opts.method,"POST");
  assert.equal(f.calls[0].opts.body.connection_id,7);
  assert.equal(f.calls[0].opts.body.sample.price,"0");
  assert.equal(f.calls[0].opts.body.settings.actions[0].type,"notify_owner");
  f.pending.shift().resolve(response());
  await flush();
  assert.match(f.output.innerHTML,/через 15 мин от события/);
  assert.match(f.output.innerHTML,/Фактически отправлено: 0/);
  assert.match(f.output.innerHTML,/&lt;img onerror=evil&gt;/);
  assert.doesNotMatch(f.output.innerHTML,/<img|data-task|<button/);
  assert.equal(f.button.disabled,false);
  f.nodes.get("#workflow-sample-price").value="";
  f.root.dispatchEvent(new Event("input"));
  assert.match(f.output.textContent,/изменился/);
  f.button.click();
  assert.equal(f.calls.length,2);
  assert.equal(f.calls[1].opts.body.sample.price,null);
  f.pending.shift().resolve({connection_id:7,outcome:"unknown",projected_notifications:null,steps:[],warnings:[],reasons:[]});
  await flush();
  assert.match(f.output.innerHTML,/Нельзя надёжно предсказать/);
  assert.match(f.output.innerHTML,/неизвестно/);
});

test("editing draft or steps invalidates late previews; older reply cannot replace newer",async()=>{
  const f=fixture();
  f.button.click();
  f.inputs.get(".workflow-delay").value="45";
  f.invalidate();
  assert.equal(f.button.disabled,false);
  f.button.click();
  assert.equal(f.calls.length,2);
  f.pending[1].resolve({...response(),steps:[{number:1,after_minutes:45,message:"new-result"}]});
  await flush();
  assert.match(f.output.innerHTML,/new-result/);
  f.pending[0].resolve({...response(),steps:[{number:1,after_minutes:15,message:"old-result"}]});
  await flush();
  assert.match(f.output.innerHTML,/new-result/);
  assert.doesNotMatch(f.output.innerHTML,/old-result/);
});

test("workspace switch and wrong response scope cannot render a stale result",async()=>{
  const f=fixture();
  f.button.click();
  f.workspaceChange();
  f.output.isConnected=false;
  f.pending.shift().resolve(response());
  await flush();
  assert.equal(f.output.innerHTML,"");
  const g=fixture();
  g.button.click();
  g.pending.shift().resolve(response(8));
  await flush();
  assert.match(g.output.textContent,/изменился/);
  assert.equal(g.button.disabled,false);
});

test("invalid draft or no active store never calls API; unknown and invalid remain distinct",()=>{
  const f=fixture();
  f.inputs.get(".workflow-delay").value="10081";
  f.button.click();
  assert.equal(f.calls.length,0);
  assert.match(f.output.textContent,/Проверьте шаги/);
  const g=fixture(null);
  g.button.click();
  assert.equal(g.calls.length,0);
  assert.match(g.output.textContent,/Выберите активный магазин/);
  assert.match(renderWorkflowPreview({outcome:"invalid",projected_notifications:null,reasons:["bad"],steps:[]},esc),/Некорректный/);
  assert.match(renderWorkflowPreview({outcome:"skipped",projected_notifications:0,reasons:[],steps:[]},esc),/не подходит/);
});
