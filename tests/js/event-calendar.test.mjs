import assert from "node:assert/strict";
import {test} from "node:test";
import {bindEventCalendar, renderEventCalendar} from "../../bot/miniapp/static/js/event-calendar.js";

const esc = value => String(value ?? "").replace(/[&<>"']/g, ch=>({"&":"&amp;","<":"&lt;",">":"&gt;","\"":"&quot;","'":"&#39;"}[ch]));
class Element extends EventTarget {
  constructor() {super();this.dataset={};this.value="";this.disabled=false;this.isConnected=true;}
  set innerHTML(v){this.html=v;this.text="";}
  get innerHTML(){return this.html||"";}
  set textContent(v){this.text=v;this.html="";}
  get textContent(){return this.text||"";}
  click(){if(!this.disabled)this.dispatchEvent(new Event("click"));}
}
const stamp="a".repeat(64);
const data=(cid=1,events={})=>({connection_id:cid,coverage:"manual_only",forecast:null,snapshot_stamp:stamp,
  today_utc:"2026-12-01",slots:Array.from({length:30},(_,i)=>events[i+1]||({slot:i+1,revision:0,event:null}))});
const event={title:"<test>",category:"Own category",event_date:"2026-12-15",source_url:"https://example.com/events",
  source_status:"seller_declared_unverified",relevance:"upcoming",days_until:14};
const flush=()=>new Promise(resolve=>setImmediate(resolve));

test("calendar renders unverified seller source as escaped text, not navigation or forecast",()=>{
  const html=renderEventCalendar(data(1,{1:{slot:1,revision:1,event}}),esc);
  assert.match(html,/&lt;test&gt;/);
  assert.match(html,/источник \(не проверен\)/);
  assert.match(html,/Не доказательство изменения спроса/);
  assert.doesNotMatch(html,/<a |href=|src=|data-confirm|data-send/);
  const past=renderEventCalendar(data(1,{1:{slot:1,revision:1,event:{...event,relevance:"past"}}}),esc);
  assert.match(past,/Дата прошла/);
  assert.doesNotMatch(past,/Перед событием вручную/);
});

test("manual edit requires explicit click, same store, revision and snapshot stamp; stale responses ignored",async()=>{
  const open=new Element(),panel=new Element(),root={querySelector:selector=>selector==="#event-calendar-read"?open:panel};
  let controls=new Map(),edit=[],remove=[],cid=1,revision=0;
  const node=key=>{if(!controls.has(key))controls.set(key,new Element());return controls.get(key);};
  panel.querySelector=key=>node(key);
  panel.querySelectorAll=key=>key==="[data-calendar-edit]"?edit:key==="[data-calendar-clear]"?remove:[...edit,...remove];
  const calls=[];
  bindEventCalendar(root,{api:(path,opts)=>new Promise(resolve=>calls.push({path,opts,resolve})),
    beginRead:()=>{const q=++revision;return()=>q===revision&&panel.isConnected;},
    getConnectionId:()=>cid,esc});
  assert.equal(calls.length,0);
  open.click();
  assert.equal(calls[0].path,"/api/seller/calendar?connection_id=1");
  assert.equal(calls[0].opts,undefined);
  calls[0].resolve(data());await flush();
  node("#event-calendar-title").value="Public release";
  node("#event-calendar-category").value="Game";
  node("#event-calendar-date").value="2026-12-15";
  node("#event-calendar-source").value="https://example.com/events";
  node("#event-calendar-save").click();
  assert.equal(calls[1].opts.method,"POST");
  assert.deepEqual(calls[1].opts.body,{slot:1,revision:0,snapshot_stamp:stamp,event:{title:"Public release",category:"Game",
    event_date:"2026-12-15",source_url:"https://example.com/events"}});
  cid=2;
  calls[1].resolve(data(1,{1:{slot:1,revision:1,event}}));await flush();
  assert.doesNotMatch(panel.innerHTML,/&lt;test&gt;/);
  const oldSave=node("#event-calendar-save");
  oldSave.click();
  assert.equal(calls.length,2);
  open.click();
  calls[2].resolve(data(1));await flush();
  assert.match(panel.textContent,/недоступен/);
});
