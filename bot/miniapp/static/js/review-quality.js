/** Local observed review quality, no population-rate or causal claims. */
export function reviewQualityMarkup() {
  return `<section class="panel">
    <div class="section-title">Качество отзывов за два периода</div>
    <p class="muted">Только сохранённые отзывы с текущим статусом «одобрен», датой создания в кэше, оценкой и точной связью с товаром. История может быть неполной. Это не полный рейтинг магазина и не причина возврата.</p>
    <button id="review-quality-read" class="btn btn-quiet">Посмотреть локальную аналитику</button>
    <div id="review-quality-result" role="status"></div>
  </section>`;
}

export function renderReviewQuality(data, {esc, number}) {
  if (data.truncated) return '<p class="muted">Более 5000 сохранённых записей. Сравнение неизвестно: безопасный лимит анализа превышен.</p>';
  const n = value => value == null ? "н/д" : esc(number(value));
  const day = value => esc(String(value || "").slice(0, 10));
  return `<p class="muted">Неполная локальная история. Два окна по 30 завершённых дней UTC, конец исключён. Доли относятся только к наблюдаемой выборке (не менее ${n(data.min_sample)} подходящих отзывов).</p>
    ${(data.periods || []).map(p => `<div class="metric-row"><span class="metric-name">${day(p.start)} — ${day(p.end)}</span></div>
      <p class="muted">Одобрено в кэше: ${n(p.approved_observed)}; с оценкой и связью с товаром: ${n(p.eligible)}; ниже 3: ${n(p.low_count)}. Средняя: ${n(p.average_rating)}; доля ниже 3: ${p.low_share == null ? "н/д" : n(p.low_share) + "%"}.</p>
      <p class="muted">Без точной связи: ${n(p.unlinked)}; неизвестная оценка: ${n(p.invalid_rating)} (могут пересекаться).</p>`).join("")}
    <p class="muted">Во всей выборке: без даты ${n(data.unknown_date)}; вне двух окон ${n(data.outside_period)}; не одобрены / статус неизвестен ${n(data.excluded_status)}. Ноль — нет наблюдений в кэше, не отсутствие отзывов. Сравнение не доказывает изменение качества или его причины.</p>`;
}

export function bindReviewQuality(root, {api, beginRead, getConnectionId, esc, number}) {
  const button = root.querySelector("#review-quality-read");
  const output = root.querySelector("#review-quality-result");
  if (!button || !output) return;
  button.addEventListener("click", async () => {
    const current = beginRead(output);
    const cid = getConnectionId();
    if (!Number.isSafeInteger(cid) || cid <= 0) {
      output.textContent = "Выберите подключённый магазин.";
      return;
    }
    output.textContent = "Загрузка локальных данных…";
    try {
      const data = await api(`/api/seller/review-quality?connection_id=${encodeURIComponent(cid)}`);
      if (!current() || getConnectionId() !== cid || data.connection_id !== cid) return;
      output.innerHTML = renderReviewQuality(data, {esc, number});
    } catch (error) {
      if (current() && getConnectionId() === cid) output.textContent = "Аналитика недоступна для текущего магазина.";
    }
  });
}
