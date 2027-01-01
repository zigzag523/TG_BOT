import assert from "node:assert/strict";
import {test} from "node:test";

globalThis.window={Telegram:{WebApp:{initData:"signed"}},localStorage:{getItem(){return null;}}};
globalThis.document={getElementById(){return null;}};
const {listingDraftText,mountCatalogueListingDraft}=await import("../../bot/miniapp/static/js/screens/catalogue_listing_draft.js?v=276");

class Node extends EventTarget {
  constructor(){super();this.isConnected=true;this.value="";this.hidden=false;this.innerHTML="";this.textContent="";}
  focus(){}
  select(){this.selected=true;}
  click(){this.dispatchEvent(new Event("click"));}
}
function fixture(row,lookup) {
  const host=new Node();
  const nodes=Object.fromEntries(["title","price","description","note","output","copy-text","prepare","copy","close"].map(k=>[k,new Node()]));
  host.querySelector=selector=>nodes[selector.match(/data-draft-([\w-]+)/)?.[1]];
  mountCatalogueListingDraft(host,row,lookup);
  return {host,nodes};
}
const row={id:"sku-private-id",name:"100 units",brand:"Exact brand",region:"us",section:"topups",price:"1.50",status:"available"};

test("draft text includes only explicit seller fields; no inferred price, profit, private SKU or provider contact",()=>{
  assert.equal(listingDraftText("","text","10"),null);
  for(const price of ["","0","-10","1e4","2.123"]) assert.equal(listingDraftText("title","text",price),null);
  const text=listingDraftText("Seller title","Seller description","12,50");
  assert.equal(text,"Название: Seller title\nЦена продажи: 12.50 ₽\n\nОписание:\nSeller description");
  assert.doesNotMatch(text,/YuPay|sku-private|1.50/);
});
test("selected exact reference private; invalid form and stale catalogue cannot prepare copy",()=>{
  let active=row;
  const {host,nodes}=fixture(row,()=>active);
  assert.match(host.innerHTML,/sku-private-id/);
  assert.match(host.innerHTML,/Ничего не публикуется/);
  assert.match(host.innerHTML,/placeholder="Введите цену"/);
  nodes.title.value="Edited title";nodes.description.value="My facts";nodes.price.value="";
  nodes.prepare.click();assert.equal(nodes.output.hidden,true);
  nodes.price.value="99";nodes.prepare.click();
  assert.equal(nodes.output.hidden,false);assert.match(nodes["copy-text"].value,/Цена продажи: 99/);
  assert.doesNotMatch(nodes["copy-text"].value,/sku-private-id|YuPay/);
  active={...row,status:"unknown"};
  nodes.prepare.click();assert.equal(nodes.output.hidden,true);assert.equal(nodes["copy-text"].value,"");
  assert.match(nodes.note.textContent,/устарели/);
  nodes.close.click();assert.equal(host.hidden,true);assert.equal(host.innerHTML,"");
});
test("unavailable row cannot open a new manual draft",()=>{
  const {host}=fixture({...row,status:"out"},()=>row);
  assert.equal(host.innerHTML,"");
});
