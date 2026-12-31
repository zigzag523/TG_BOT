/** Synthetic draft preview. No activation action, saved history or Playerok read. */
export function readWorkflowDraft(root) {
  const val = (id) => root.querySelector(`#${id}`).value.trim();
  const minimum = Number(val("workflow-min-price") || 0);
  const maximum = val("workflow-max-price") === "" ? null : Number(val("workflow-max-price"));
  if (!Number.isSafeInteger(minimum) || minimum < 0 || minimum > 1000000000
      || (maximum !== null && (!Number.isSafeInteger(maximum) || maximum < minimum || maximum > 1000000000))) {
    throw new Error("Проверьте диапазон суммы.");
  }
  const actions = Array.from(root.querySelectorAll("#workflow-step-list .workflow-step")).map((row) => ({
    type: "notify_owner", delay_minutes: Number(row.querySelector(".workflow-delay").value || 0),
    message: row.querySelector(".workflow-message").value.trim()
  }));
  if (!actions.length || actions.length > 5 || actions.some((action) => !Number.isSafeInteger(action.delay_minutes)
      || action.delay_minutes < 0 || action.delay_minutes > 10080 || action.message.length > 240)) {
    throw new Error("Проверьте шаги, текст и задержки (0–10 080 минут).");
  }
  return {trigger: val("workflow-trigger"), item_id: val("workflow-item-id"),
    buyer_id: val("workflow-buyer-id"), min_price: minimum, max_price: maximum, actions};
}

export function readWorkflowSample(root) {
  const val = (field) => root.querySelector(`#workflow-sample-${field}`).value.trim() || null;
  return {direction: val("direction"), status: val("status"), item_id: val("item"),
    buyer_id: val("buyer"), price: val("price")};
}

export function renderWorkflowPreview(data, esc) {
  const labels = {matched: "Условия выполнены на примере", skipped: "Пример не подходит",
    unknown: "Нельзя надёжно предсказать результат", invalid: "Некорректный сценарий или пример"};
  const projected = Number.isSafeInteger(data.projected_notifications) && data.projected_notifications >= 0
    ? data.projected_notifications : "неизвестно";
  const reasons = (Array.isArray(data.reasons) ? data.reasons : [])
    .map(text => `<div>${esc(text)}</div>`).join("");
  const steps = data.outcome === "matched" && Array.isArray(data.steps) ? data.steps.map(step =>
    `<div class="workflow-preview-step"><span>Шаг ${esc(step.number)} · ${step.after_minutes === 0
      ? "сразу" : `через ${esc(step.after_minutes)} мин от события`}</span><span>Владельцу: ${esc(step.message).replace(/\n/g, "<br>")}</span></div>`
  ).join("") : "";
  const warnings = (Array.isArray(data.warnings) ? data.warnings : [])
    .map(text => `<p class="muted">${esc(text)}</p>`).join("");
  return `<div class="workflow-preview"><strong>${esc(labels[data.outcome] || "Неизвестный результат")}</strong>
    <div>Прогноз числа уведомлений: ${esc(projected)}. Фактически отправлено: 0.</div>
    ${reasons}${steps}${warnings}</div>`;
}

export function mountWorkflowPreview(root, {api, beginRead, connectionId, esc}) {
  const button = root.querySelector("#workflow-simulate");
  const output = root.querySelector("#workflow-simulation-result");
  const invalidate = () => {
    beginRead(output);
    output.textContent = "Пример или черновик изменился. Нажмите «Проверить на примере» заново.";
    button.disabled = false;
  };
  root.addEventListener("input", invalidate);
  root.addEventListener("change", invalidate);
  button.addEventListener("click", async () => {
    let settings, sample;
    try {
      settings = readWorkflowDraft(root);
      sample = readWorkflowSample(root);
      if (!Number.isSafeInteger(connectionId) || connectionId <= 0) {
        throw new Error("Выберите активный магазин и обновите страницу.");
      }
    } catch (error) {
      invalidate(); output.textContent = error.message; return;
    }
    const current = beginRead(output);
    const fingerprint = JSON.stringify({settings, sample});
    button.disabled = true;
    output.textContent = "Проверяем вымышленный пример…";
    try {
      const data = await api("/api/automations/workflow-preview", {
        method: "POST", body: {connection_id: connectionId, settings, sample}
      });
      if (!current()) return;
      if (data.connection_id !== connectionId
          || fingerprint !== JSON.stringify({settings: readWorkflowDraft(root), sample: readWorkflowSample(root)})) {
        invalidate(); return;
      }
      output.innerHTML = renderWorkflowPreview(data, esc);
    } catch (error) {
      if (current()) output.textContent = error.message;
    } finally {
      if (current()) button.disabled = false;
    }
  });
  return invalidate;
}
