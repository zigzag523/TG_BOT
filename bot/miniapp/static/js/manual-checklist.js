/** Ephemeral order-specific manual checks; nothing is saved, sent, or marked delivered. */
const COMMON = [
  "В Playerok сверил магазин, ID сделки и фактический статус. Если статус изменился, остановился для ручной сверки.",
  "Сверил товар и актуальные инструкции продавца; уточнил необходимые параметры (регион, количество и др.), если они нужны. Неизвестное не считаю проверенным.",
  "Вручную проверил фактический результат работы или передачи товара по этой сделке.",
  "Проверил допустимые доказательства исполнения без паролей, кодов, контактов или иных секретов.",
  "Отдельно проверил, требуется ли разрешённое действие в официальном интерфейсе Playerok. Сам чек-лист ничего не подтверждает."
];

export function mountManualChecklist(container, {dealId, observedStatus, current, esc}) {
  if (!current() || !["PAID", "SENT"].includes(observedStatus)) return;
  container.innerHTML = `<section class="section-spaced"><h3 class="section-title">Ручная проверка сделки ${esc(dealId)}</h3>
    <p class="muted">Сохранённый статус: ${esc(observedStatus)}. Это не актуальный статус Playerok. Отметки только в открытом экране; они сбрасываются при обновлении, выборе другой записи или выходе. Они не доказывают исполнение, не меняют статус и не отправляют сообщения.</p>
    ${COMMON.map((step, index) => `<label class="metric-row"><span class="metric-name">${esc(step)}</span><input type="checkbox" data-manual-step="${index}" aria-label="${esc(step)}"></label>`).join("")}
    <p class="muted" data-manual-progress role="status">Отмечено 0 из ${COMMON.length}. Не подтверждает выполнение.</p></section>`;
  const fields = Array.from(container.querySelectorAll("[data-manual-step]"));
  const progress = container.querySelector("[data-manual-progress]");
  fields.forEach(field => field.addEventListener("change", () => {
    if (!current()) {
      fields.forEach(input => { input.checked = false; });
      if (container.querySelector("[data-manual-progress]") === progress) container.textContent = "";
      return;
    }
    const count = fields.filter(input => input.checked === true).length;
    if (progress) progress.textContent = `Отмечено ${count} из ${COMMON.length}. Не подтверждает выполнение.`;
  }));
}
