/** Standalone dormant G2Bulk account and variable price preview; no checkout. */
import { api, beginRead, esc, state } from "../core.js?v=266";

const root="/api/plugins/g2bulk/account";
const ownShop=()=>{
  const dash=state.bootstrap?.dashboard;
  const active=(dash?.connections||[]).filter(row=>row.active===true);
  return state.bootstrap?.user?.can_read_g2bulk_account===true&&dash?.can_manage_connections===true&&
    dash.active_connection_status==="active"&&active.length===1&&active[0].status==="active"&&
    Number.isSafeInteger(active[0].id)&&active[0].id>0?String(active[0].id):null;
};
const uid=value=>typeof value==="string"&&/^USR[0-9]{6}[A-Z0-9]{12}$/.test(value);
const money=value=>typeof value==="string"&&/^[0-9]{1,12}(?:\.[0-9]{1,8})?$/.test(value);
export function g2bulkAccountMarkup(data,shop){
  if(data?.shop!==shop||data.can_submit!==false)return '<p class="muted">Ответ не относится к выбранному магазину.</p>';
  if(data.connected===false)return '<p class="muted">Аккаунт G2Bulk не подключён.</p>';
  if(data.connected!==true||!uid(data.user_uid))return '<p class="muted">Подключение не подтверждено.</p>';
  return `<p><strong>Сохранённое подключение G2Bulk</strong> · ${esc(data.user_uid)}</p>${money(data.balance_usd)?`<p>Баланс поставщика: ${esc(data.balance_usd)} USD</p>`:""}<p class="muted">Это не баланс TG_BOT. Покупки недоступны.</p>`;
}
export function g2bulkVariableMarkup(data,body,account){
  if(data?.shop!==body.shop||data.user_uid!==account||!uid(account)||data.product_id!==Number(body.product_id)||
     data.card_value!==body.card_value||data.value_currency!==body.value_currency||data.quantity!==1||
     data.currency!=="USD"||data.price_basis!=="public_variable_preview"||data.quote_reserved!==false||
     data.can_submit!==false||!money(data.total_usd))return '<p class="muted">Точная цена не подтверждена.</p>';
  return `<p><strong>Справочная цена: ${esc(data.total_usd)} USD</strong></p><p>${esc(data.card_value)} ${esc(data.value_currency)} · 1 карта.</p><p class="muted">Цена не зарезервирована. ${data.supplier_balance_sufficient===true?"Баланс поставщика достаточен.":"Достаточность баланса поставщика не подтверждена."} Покупки отключены.</p>`;
}
export function mountG2bulkAccount(host){
  if(!host)return;
  beginRead(host);
  if(!ownShop()){host.textContent="";return;}
  host.innerHTML='<details><summary class="section-title">G2Bulk · подключение и цены</summary><p class="muted">Отдельное подключение, только проверка и просмотр цен.</p><div class="toolbar"><button class="btn btn-quiet" data-g2-status>Проверить сохранённое подключение</button><button class="btn btn-quiet" data-g2-profile disabled>Проверить баланс</button></div><label class="field-label">Ключ G2Bulk<input type="password" class="field" maxlength="512" autocomplete="off" data-g2-key></label><button class="btn btn-quiet" data-g2-connect>Подключить / заменить ключ</button><div data-g2-result role="status" aria-live="polite"></div><details><summary>Цена переменного номинала</summary><label class="field-label">ID товара из каталога G2Bulk<input class="field" inputmode="numeric" maxlength="16" data-g2-product></label><label class="field-label">Номинал карты<input class="field" inputmode="decimal" maxlength="21" data-g2-value></label><label class="field-label">Валюта номинала<input class="field" maxlength="3" placeholder="USD" data-g2-currency></label><button class="btn btn-quiet" data-g2-preview disabled>Показать цену</button><div data-g2-quote role="status" aria-live="polite"></div></details></details>';
  const get=k=>host.querySelector("[data-g2-"+k+"]");
  const status=get("status"),profile=get("profile"),connect=get("connect"),key=get("key"),result=get("result"),
    product=get("product"),value=get("value"),currency=get("currency"),preview=get("preview"),quote=get("quote");
  if(!status||!profile||!connect||!key||!result||!product||!value||!currency||!preview||!quote)return;
  let account=null,accountBusy=false;
  const connected=()=>{profile.disabled=preview.disabled=accountBusy||!account;};
  const clear=()=>{beginRead(quote);quote.textContent="";connected();};
  const read=async(action,token)=>{
    const shop=ownShop();
    const current=beginRead(host);
    if(!shop)return;
    const same=()=>current()&&ownShop()===shop;
    accountBusy=true;beginRead(quote);status.disabled=connect.disabled=profile.disabled=preview.disabled=true;quote.textContent="";
    result.textContent="Проверяем подключение…";
    try{
      const data=action==="connect"?await api(root+"/connect",{method:"POST",body:{shop,token}}):
        await api(root+"/"+action+"?"+new URLSearchParams({shop}));
      if(!same())return;
      account=data?.shop===shop&&data.connected===true&&data.can_submit===false&&uid(data.user_uid)?data.user_uid:null;
      result.innerHTML=g2bulkAccountMarkup(data,shop);
    }catch{if(same()){account=null;result.textContent="Подключение не подтверждено. Проверьте сохранённый ключ и повторите проверку."}}
    finally{if(same()){accountBusy=false;status.disabled=connect.disabled=false;connected();}}
  };
  status.addEventListener("click",()=>{if(!status.disabled)void read("status");});
  profile.addEventListener("click",()=>{if(!profile.disabled)void read("profile");});
  connect.addEventListener("click",()=>{
    if(connect.disabled)return;
    const token=key.value.trim();key.value="";
    if(token)void read("connect",token);
  });
  for(const field of [product,value,currency])field.addEventListener("input",clear);
  preview.addEventListener("click",async()=>{
    const shop=ownShop(),bound=account;
    const body={shop,product_id:product.value.trim(),card_value:value.value.trim(),value_currency:currency.value.trim().toUpperCase()};
    if(!shop||!bound||preview.disabled||!/^[1-9][0-9]{0,15}$/.test(body.product_id)||!money(body.card_value)||!/^[A-Z]{3}$/.test(body.value_currency)){quote.textContent="Укажите точный ID, номинал и валюту.";return;}
    const current=beginRead(quote);
    const same=()=>current()&&ownShop()===shop&&account===bound&&!accountBusy&&product.value.trim()===body.product_id&&value.value.trim()===body.card_value&&currency.value.trim().toUpperCase()===body.value_currency;
    preview.disabled=true;quote.textContent="Получаем справочную цену…";
    try{
      const data=await api(root+"/variable-preview?"+new URLSearchParams(body));
      if(same())quote.innerHTML=g2bulkVariableMarkup(data,body,bound);
    }catch{if(same())quote.textContent="Цена недоступна. Проверьте ID, номинал и валюту.";}
    finally{if(same())connected();}
  });
}
