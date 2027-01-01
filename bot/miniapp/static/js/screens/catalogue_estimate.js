/** Hypothetical, server-computed margin for a selected catalogue SKU; no order or binding. */
import { api, beginRead, esc, state } from "../core.js?v=266";

const fieldSpecs = [
  ["usd_rub","Курс, ₽ за 1 USD","Например 95.00"],
  ["supplier_fee_rub","Поставщик · фикс. расходы, ₽","0, если нет"],
  ["supplier_fee_percent","Поставщик · расходы, %","0, если нет"],
  ["funding_fee_rub","Допол. комиссия пополнения, ₽","0, если включена в курс"],
  ["markup_rub","Наценка сервиса · фикс. ₽","0, если нет"],
  ["markup_percent","Наценка сервиса, %","0, если нет"],
  ["commission_percent","Playerok · комиссия продажи, %","Укажите для категории"],
  ["withdrawal_percent","Комиссия вывода, %","0, только если комиссии нет"],
];
const percentFields = new Set(["supplier_fee_percent","markup_percent","commission_percent","withdrawal_percent"]);
const decimal = value => {
  const text = String(value ?? "").trim().replace(",", ".");
  return /^[0-9]{1,12}(?:\.[0-9]{1,10})?$/.test(text) ? text : null;
};
const positive = value => value !== null && /[1-9]/.test(value);
const toMinor = text => {
  const [whole,fraction=""] = text.split(".");
  return Number(whole)*100 + Number(fraction.padEnd(2,"0"));
};
const activeShop = dashboard => {
  const active = (dashboard?.connections || []).filter(row => row.active === true);
  if (active.length !== 1 || active[0].status !== "active" || !/^[1-9][0-9]*$/.test(String(active[0].id))) return null;
  return String(active[0].id);
};
const validRef = row => row?.status === "available" && /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/i.test(row.id || "") &&
  ["topups","vouchers"].includes(row.section) && Number.isFinite(Date.parse(row.loadedAt)) &&
  Date.parse(row.loadedAt) <= Date.now() && Date.now() - Date.parse(row.loadedAt) < 600000;

export function catalogueEstimateBody(row, dashboard, sale, values) {
  const shop = activeShop(dashboard);
  if (!shop) return {reason:"Выберите свой подтверждённый магазин для оценки."};
  if (!validRef(row)) return {reason:"Обновите подтверждённый товар в каталоге."};
  const planned_sale_rub = decimal(sale);
  if (!positive(planned_sale_rub) || !/^[0-9]{1,8}(?:\.[0-9]{1,2})?$/.test(planned_sale_rub))
    return {reason:"Укажите положительную планируемую цену продажи в рублях (до двух знаков)."};
  const body={shop,sku_id:row.id,section:row.section,observed_at:row.loadedAt,planned_sale_rub};
  for (const [key,label] of fieldSpecs) {
    const value=decimal(values[key]);
    if (value === null || key==="usd_rub" && (!positive(value) || !/^[0-9]{1,8}(?:\.[0-9]{1,10})?$/.test(value)) ||
        key!=="usd_rub" && !/^[0-9]{1,12}(?:\.[0-9]{1,2})?$/.test(value) ||
        percentFields.has(key) && (Number(value)>100 || (["commission_percent","withdrawal_percent"].includes(key) && Number(value)>=100)))
      return {reason:`Укажите «${label}» явно. Если расходов нет, введите ноль.`};
    body[key]=value;
  }
  if (values.funding_in_fx !== "yes" && values.funding_in_fx !== "no")
    return {reason:"Укажите, включена ли комиссия пополнения в курс."};
  body.funding_in_fx=values.funding_in_fx==="yes";
  if (body.funding_in_fx && positive(body.funding_fee_rub))
    return {reason:"Комиссию, уже включённую в курс, нельзя учитывать повторно. Укажите 0 ₽."};
  return {body};
}

const minorKeys = ["base_minor","fee_minor","markup_minor","total_minor","planned_sale_minor",
  "commission_minor","withdrawal_minor","net_minor","profit_minor"];
export function catalogueEstimateMarkup(result, body) {
  const exact = result?.shop === body.shop && result.sku_id === body.sku_id && result.section === body.section && result.observed_at === body.observed_at &&
    result.currency === "RUB" && result.estimate_only === true && result.can_submit === false;
  if (!exact && result?.status !== "unknown") return '<p class="muted">Не удалось подтвердить результат оценки. Повторите расчёт.</p>';
  if (result?.status !== "estimate" || !minorKeys.every(key => Number.isSafeInteger(result[key]) && (key === "profit_minor" || result[key]>=0)) ||
      result.planned_sale_minor !== toMinor(body.planned_sale_rub))
    return `<p class="muted">Оценка недоступна: ${esc(result?.reason_message || result?.message || "проверьте данные и обновите каталог.")}</p>`;
  const rub = key => {
    const raw = String(Math.abs(result[key])).padStart(3,"0");
    const whole = raw.slice(0,-2).replace(/\B(?=(\d{3})+(?!\d))/g," ");
    return (result[key]<0?"−":"") + whole + "," + raw.slice(-2) + " ₽";
  };
  return `<div class="workflow-step"><strong>Предварительная оценка · не фактическая прибыль</strong>
    <div class="metric-row"><span>Цена поставщика в ₽</span><strong>${rub("base_minor")}</strong></div>
    <div class="metric-row"><span>Расходы и наценка</span><strong>${rub("fee_minor")} + ${rub("markup_minor")}</strong></div>
    <div class="metric-row"><span>Стоимость закупки</span><strong>${rub("total_minor")}</strong></div>
    <div class="metric-row"><span>Комиссия продажи / вывода</span><strong>${rub("commission_minor")} / ${rub("withdrawal_minor")}</strong></div>
    <div class="metric-row"><span>Планируемое поступление</span><strong>${rub("net_minor")}</strong></div>
    <div class="metric-row"><span>Оценочная прибыль</span><strong>${rub("profit_minor")}</strong></div>
    ${result.profit_minor <= 0 ? '<p class="muted">При указанных условиях ожидается убыток или нулевая прибыль.</p>' : ""}
    <p class="muted">По запланированной цене и введённым расходам. Фактическая прибыль станет известна только по подтверждённым операциям. Ничего не закупается.</p></div>`;
}

export function mountCatalogueEstimate(host, row, lookup, plannedPrice) {
  if (!host || !plannedPrice) return;
  host.innerHTML=`<details class="comparison-diagnostics"><summary>Оценить прибыль до привязки</summary>
    <p class="muted">Используется цена продажи из черновика. Заполните известные расходы; неизвестные значения не считаются нулём.</p>
    <div class="bulk-form">${fieldSpecs.map(([key,label,hint])=>`<label class="field-label">${esc(label)}<input class="field" inputmode="decimal" maxlength="17" placeholder="${esc(hint)}" data-estimate-${key}></label>`).join("")}</div>
    <label class="field-label">Комиссия пополнения включена в указанный курс?<select class="field" data-estimate-funding_in_fx><option value="">Выберите</option><option value="yes">Да</option><option value="no">Нет</option></select></label>
    <button type="button" class="btn btn-quiet" data-estimate-run>Рассчитать оценку</button>
    <div data-estimate-result role="status" aria-live="polite"></div></details>`;
  const get = key => host.querySelector("[data-estimate-"+key+"]");
  const button=get("run"), result=get("result");
  const controls=[...fieldSpecs.map(([key])=>get(key)),get("funding_in_fx")];
  const reset=()=>{beginRead(host);button.disabled=false;result.textContent="";};
  for(const field of [...controls,plannedPrice]){field.addEventListener("input",reset);field.addEventListener("change",reset);}
  const build=()=>{
    const latest=lookup(row.id);
    if (!latest || latest.loadedAt!==row.loadedAt || latest.section!==row.section || latest.brand!==row.brand ||
        latest.name!==row.name || latest.region!==row.region || latest.price!==row.price)
      return {reason:"Товар изменился. Выберите актуальный SKU заново."};
    const values=Object.fromEntries(fieldSpecs.map(([key])=>[key,get(key).value]));
    values.funding_in_fx=get("funding_in_fx").value;
    return catalogueEstimateBody(latest,state.bootstrap?.dashboard,plannedPrice.value,values);
  };
  button.addEventListener("click",async()=>{
    const {body,reason}=build();
    const current=beginRead(host);
    if(!body){result.textContent=reason;return;}
    button.disabled=true;result.textContent="Рассчитываем предварительную оценку…";
    try{
      const response=await api("/api/plugins/yupay/catalog/estimate",{method:"POST",body});
      if(!current()) return;
      const latest=build();
      if (JSON.stringify(latest.body)!==JSON.stringify(body)) {
        result.textContent=latest.reason || "Данные изменились. Повторите оценку.";
        return;
      }
      result.innerHTML=catalogueEstimateMarkup(response,body);
    }catch(error){
      if(current()) result.textContent="Оценка недоступна. "+error.message;
    }finally{if(current())button.disabled=false;}
  });
}
