import assert from "node:assert/strict";
import {test} from "node:test";
globalThis.window={Telegram:{WebApp:{initData:"fixture-signed"}},setTimeout,clearTimeout};
globalThis.document={getElementById:()=>null};
const {state}=await import("../../bot/miniapp/static/js/core.js?v=266");
const {mappingRequestBody,mappingRequestMarkup}=await import("../../bot/miniapp/static/js/screens/catalogue_mapping_request.js?v=315");
const {mappingDecision,mappingHistoryCard,validMappingRequest}=await import("../../bot/miniapp/static/js/procurement-mapping-requests.js?v=324");
const ITEM="00000000-0000-4000-8000-000000000001";
const SKU="00000000-0000-4000-8000-000000000002";
const now=Date.now();
const row={id:SKU,brand:"Roblox",name:"<img src=x>",status:"available",section:"vouchers",region:"us",price:"0.80",
  loadedAt:new Date(now-100).toISOString(),exactVoucher:true,brandSlug:"roblox"};
const dashboard={can_manage_connections:true,active_connection_status:"active",connections:[{id:7,active:true,status:"active"}]};
const values={game:"Roblox",amount:"50",unit:"Robux",platform:"Roblox",variant:"standard",terms:"fixture",listing_spec_ref:ITEM,confirm:true};
test("exact fresh voucher and explicit structured seller spec only",()=>{
 const body=mappingRequestBody(row,{id:ITEM},values,dashboard,now);
 assert.deepEqual(body,{shop:7,item_id:ITEM,sku_id:SKU,observed_at:row.loadedAt,product:{
   game:"Roblox",kind:"gift_card",amount:"50",unit:"Robux",region:"us",platform:"Roblox",fulfillment:"voucher_code",variant:"standard",terms:"fixture"},
   listing_spec_ref:ITEM,confirm:true});
 assert.equal(mappingRequestBody(row,{id:ITEM},{...values,confirm:false},dashboard,now),null);
 assert.equal(mappingRequestBody(row,{id:ITEM},{...values,amount:"50.0"},dashboard,now),null);
 assert.equal(mappingRequestBody({...row,status:"unknown"},{id:ITEM},values,dashboard,now),null);
 state.bootstrap={user:{can_request_procurement_mapping:false},dashboard};
 assert.equal(mappingRequestMarkup(row),"");
 state.bootstrap.user.can_request_procurement_mapping=true;
 assert.match(mappingRequestMarkup(row),/автозакупка пока выключена/);
});
test("owner identity approval needs exact fingerprint and three document refs; never a purchase",()=>{
 const request={request_id:"a".repeat(32),revision:"b".repeat(64),shop:7,item_id:ITEM,sku_id:SKU,sku_name:"<img src=x>",
   status:"pending",product:mappingRequestBody(row,{id:ITEM},values,dashboard,now).product,listing_spec_ref:ITEM,
   can_withdraw:false,can_review:true,can_revoke:false,can_submit:false};
 assert.equal(validMappingRequest(request),true);
 assert.equal(mappingDecision(request,"approve",{confirm:true}),null);
 const checked={confirm:true,supplier_spec_ref:"spec",provider_authority_ref:"provider",distribution_authority_ref:"rights",ttl_days:7};
 assert.deepEqual(mappingDecision(request,"approve",checked),{request_id:request.request_id,revision:request.revision,...checked});
 assert.equal(mappingDecision({...request,can_review:false},"approve",checked),null);
 assert.equal(mappingDecision({...request,can_submit:true},"approve",checked),null);
 assert.match(mappingHistoryCard(request,true),/&lt;img src=x&gt;/);
 assert.doesNotMatch(mappingHistoryCard(request,false),/data-map-decision="approve"/);
 assert.match(mappingHistoryCard({...request,status:"approved"},true),/автозакупка ещё не активирована/);
});
