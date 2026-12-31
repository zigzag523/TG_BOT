import assert from "node:assert/strict";
import {test} from "node:test";
import {bindSkuJournal,renderSkuJournal} from "../../bot/miniapp/static/js/sku-review-journal.js";
const esc=value=>String(value??"").replace(/[&<>]/g,ch=>({"&":"&amp;","<":"&lt;",">":"&gt;"}[ch]));
const number=value=>String(value);
class Element extends EventTarget {
  constructor(){super();this.value="";this.disabled=false;this.dataset={};this.isConnected=true;}
  set innerHTML(v){this.html=v;this.text="";}
  get innerHTML(){return this.html||"";}
  set textContent(v){this.text=v;this.html="";}
  get textContent(){return this.text||"";}
  click(){if(!this.disabled)this.dispatchEvent(new Event("click"));}
}
const stamp="a".repeat(64);
const data=(cid=1,entries={})=>({connection_id:cid,coverage:"local_observations_unknown",snapshot_stamp:stamp,
  today_utc:"2026-12-01",slots:Array.from({length:20},(_,i)=>entries[i+1]||({slot:i+1,revision:0,entry:null}))});
const entry={item_id:"<unsafe>",kind:"cost",state:"planned",due_on:null,
  baseline:{at:"2026-12-01T00:00:00Z",price:100,status:"APPROVED"},followup:null};
const flush=()=>new Promise(r=>setImmediate(r));

test("journal shows local snapshots, unknown follow-up and no causal or trading control",()=>{
  const html=renderSkuJournal(data(1,{1:{slot:1,revision:1,entry}}),esc,number);
  assert.match(html,/&lt;unsafe&gt;/);
  assert.match(html,/Более позднее локальное наблюдение: неизвестно/);
  assert.match(html,/не доказывает эффект/);
  assert.match(html,/цена \(локальное наблюдение\): 100/);
  assert.doesNotMatch(html,/data-confirm|data-purchase|data-price|href=/);
});

test("explicit own-store GET and POST contain exact slot/revision/stamp; stale context ignored",async()=>{
  const open=new Element(),panel=new Element(),root={querySelector:sel=>sel==="#sku-journal-read"?open:panel};
  const controls=new Map(),node=key=>{if(!controls.has(key))controls.set(key,new Element());return controls.get(key);};
  panel.querySelector=node;panel.querySelectorAll=()=>[];
  let cid=1,rev=0;
  const calls=[];
  bindSkuJournal(root,{api:(path,opts)=>new Promise(resolve=>calls.push({path,opts,resolve})),
    beginRead:()=>{const q=++rev;return()=>q===rev&&panel.isConnected;},getConnectionId:()=>cid,esc,number});
  assert.equal(calls.length,0);
  open.click();assert.equal(calls[0].path,"/api/seller/sku-review-journal?connection_id=1");
  assert.equal(calls[0].opts,undefined);
  calls[0].resolve(data());await flush();
  node("#sku-journal-item").value="sku-1";node("#sku-journal-kind").value="stock";
  node("#sku-journal-date").value="2026-12-15";
  node("#sku-journal-save").click();
  assert.equal(calls[1].opts.method,"POST");
  assert.deepEqual(calls[1].opts.body,{slot:1,revision:0,operation:"create",snapshot_stamp:stamp,
    entry:{item_id:"sku-1",kind:"stock",due_on:"2026-12-15"}});
  cid=2;calls[1].resolve(data(1,{1:{slot:1,revision:1,entry}}));await flush();
  assert.doesNotMatch(panel.innerHTML,/unsafe/);
  node("#sku-journal-save").click();assert.equal(calls.length,2);
  open.click();calls[2].resolve(data(1));await flush();assert.match(panel.textContent,/недоступен/);
});
