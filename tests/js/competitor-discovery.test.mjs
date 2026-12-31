import assert from "node:assert/strict";
import { test } from "node:test";
const nodes=new Map();
class Element extends EventTarget {
  constructor(id){super();this.id=id;this.isConnected=true;this.open=false;this.style={};this.dataset={};
    this.classList={add(){},remove(){},toggle(){},contains(){return false;}};this.innerHTML="";this.value="";}
  querySelector(){return null;}
  querySelectorAll(){return [];}
  setAttribute(){} removeAttribute(){}
}
const el=id=>{if(!nodes.has(id))nodes.set(id,new Element(id));return nodes.get(id);};
globalThis.document={getElementById:el,querySelector:()=>el("search-own"),querySelectorAll:()=>[],
  body:new Element("body"),documentElement:new Element("html"),addEventListener(){}};
globalThis.window={Telegram:{WebApp:{initData:"fixture",ready(){},expand(){}}},localStorage:{getItem(){return null;}},
  setTimeout,clearTimeout};
const {state}=await import("../../bot/miniapp/static/js/core.js?v=202");
const {renderCompetitors,loadCompetitors}=await import("../../bot/miniapp/static/js/screens/competitors.js?v=191");
const root=el("view");
let rows=[], calls=[], failure=false;
globalThis.fetch=async(path,opts)=>{
  calls.push([path,opts.method]);
  if(path==="/api/competitors")return failure
    ?{ok:false,status:503,json:async()=>({message:"Unavailable"})}
    :{ok:true,status:200,json:async()=>({items:rows})};
  if(path==="/api/competitors/recommendations")return {ok:true,status:200,json:async()=>({items:[]})};
  throw Error("unexpected API "+path);
};
const tick=()=>new Promise(resolve=>setImmediate(resolve));
async function render(items,features=["competitor_prices","edit_items"],fail=false){
  rows=items;calls=[];failure=fail;
  for(const id of [...nodes.keys()]) if(id!=="view")nodes.delete(id);
  state.bootstrap={dashboard:{features,connections:[{id:1,active:true}]}};
  renderCompetitors();await tick();
}
test("returning seller sees observations and recommendations before collapsed setup and current rule status",async()=>{
  await render([{id:7,item_id:"peer",label:"Watch",enabled:true,history:[],
    rule:{own_item_name:"My product",own_item_id:"own",auto_apply:true}}]);
  const markup=root.innerHTML;
  assert.ok(markup.indexOf('id="competitor-watch-list"')<markup.indexOf('id="competitor-link-setup"'));
  assert.ok(markup.indexOf('id="competitor-recommendations"')<markup.indexOf('id="competitor-watch-setup"'));
  assert.equal(el("competitor-watch-setup").open,false);
  const card=el("competitor-watch-list").innerHTML;
  assert.match(card,/My product/);
  assert.match(card,/Автоснижение: включено/);
  assert.match(card,/<details class="studio-card-details"><summary>Настроить связанную карточку и стратегию/);
  assert.match(card,/data-save-competitor-rule="7"/);
  assert.match(card,/data-toggle-competitor="7"/);
  assert.deepEqual(calls,[["/api/competitors/recommendations","GET"],["/api/competitors","GET"]]);
});
test("known empty list opens add form, but failure does not pretend there are no watches",async()=>{
  await render([]);
  assert.equal(el("competitor-watch-setup").open,true);
  assert.equal(el("competitor-link-setup").open,false);
  assert.match(el("competitor-watch-list").innerHTML,/форме ниже/);
  el("competitor-watch-setup").open=false;await loadCompetitors();
  assert.equal(el("competitor-watch-setup").open,false);
  await render([],["competitor_prices"],true);
  assert.equal(el("competitor-watch-setup").open,false);
  assert.match(el("competitor-watch-list").innerHTML,/Unavailable/);
});
test("gated screen exposes no setup or requests",async()=>{
  await render([],[]);
  assert.doesNotMatch(root.innerHTML,/competitor-watch-setup/);
  assert.deepEqual(calls,[]);
});
