import assert from "node:assert/strict";
import {test} from "node:test";
import {takeNotificationRef,notificationTargetCard,loadNotificationTarget} from "../../bot/miniapp/static/js/notification-target.js";

const ref="A".repeat(24);
test("reference is opaque, removed from address, and duplicate values are ignored",()=>{
  let replaced;
  const win={location:{href:`https://test.example/?tg_ref=${ref}&other=one#fragment`},history:{replaceState:(_,__,url)=>replaced=url}};
  assert.equal(takeNotificationRef(win),ref);
  assert.equal(replaced,"https://test.example/?other=one#fragment");
  win.location.href=`https://test.example/?tg_ref=${ref}&tg_ref=${ref}`;
  assert.equal(takeNotificationRef(win),null);
});
test("read-only card escapes all local text and neutralizes unavailable references",()=>{
  const text=notificationTargetCard({available:true,kind:"deal",connection_id:1,deal_id:"<id>",item_name:"<img>",store_label:"<store>",status:"PAID"});
  assert.match(text,/&lt;img&gt;/);
  assert.match(text,/Оплачена/);
  assert.doesNotMatch(text,/<img>/);
  assert.doesNotMatch(text,/<button/);
  assert.match(notificationTargetCard({available:false}),/Ссылка больше недоступна/);
});
test("signed query gets only opaque target; stale navigation is suppressed",async()=>{
  let path,show=0,current=true;
  await loadNotificationTarget(ref,async p=>{path=p;current=false;return {available:false}},()=>current,()=>show++);
  assert.equal(path,`/api/notification-target?ref=${ref}`);
  assert.equal(show,0);
  current=true;
  await loadNotificationTarget(ref,async()=>{throw Error("synthetic")},()=>current,html=>{assert.match(html,/недоступна/);show++});
  assert.equal(show,1);
});
