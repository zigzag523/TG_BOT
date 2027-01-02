import { test } from "node:test";
import assert from "node:assert/strict";
globalThis.document={getElementById:()=>null};
globalThis.window={Telegram:{WebApp:{initData:"fixture"}},localStorage:{getItem(){return null;}}};
const {chatDisplayTitle,chatSenderTitle}=await import("../../bot/miniapp/static/js/screens/crm.js");
test("explicit platform dialogue and messages are labeled; absent metadata is not guessed",()=>{
  assert.equal(chatDisplayTitle({chat_type:"NOTIFICATIONS",participants:[{label:"Buyer"}]}),"Уведомления Playerok");
  assert.equal(chatDisplayTitle({chat_type:"SUPPORT",participants:[]}),"Поддержка Playerok");
  assert.equal(chatDisplayTitle({chat_type:"PM",participants:[{label:"Buyer"}]}),"Buyer");
  assert.equal(chatDisplayTitle({participants:[]}),"Собеседник не определён");
  const map=new Map([["buyer","Buyer"]]);
  assert.equal(chatSenderTitle({sender_id:"buyer",system_message:true},map),"Системное сообщение Playerok");
  assert.equal(chatSenderTitle({sender_id:"buyer",text:"{{ITEM_PAID}}"},map),"Buyer");
  assert.equal(chatSenderTitle({text:"Notification"},map),"Отправитель не определён");
});
