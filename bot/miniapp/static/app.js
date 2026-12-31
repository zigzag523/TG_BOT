/** Точка входа Mini App: маршрутизация экранов и обвязка событий.
 *
 * Раньше весь код лежал в этом файле; теперь экраны — ES-модули в `js/` (P1-05).
 */
import { renderAccount } from "./js/screens/account.js?v=191";
import { loadAnalytics, renderAnalytics } from "./js/screens/analytics.js?v=192";
import { loadCompetitors, renderCompetitors } from "./js/screens/competitors.js?v=193";
import { api, applyBootstrap, closeMoreMenu, initData, pageHeader, registerAppAction, registerRetry, setActiveNav, showError, state, toggleMoreMenu, updateWorkspaceChrome, view } from "./js/core.js?v=191";
import { renderCrm } from "./js/screens/crm.js?v=192";
import { loadDelivery, renderDelivery } from "./js/screens/delivery.js?v=192";
import { renderHome } from "./js/screens/home.js?v=193";
import { loadItems, renderItems } from "./js/screens/items.js?v=193";
import { renderOperations } from "./js/screens/operations.js?v=191";
import { renderPlugins } from "./js/screens/plugins.js?v=191";
import { renderTools } from "./js/screens/tools.js?v=193";
import { renderWallet } from "./js/screens/wallet.js?v=193";

import { takeNotificationRef, loadNotificationTarget } from "./js/notification-target.js?v=191";
import { initStudioSelects, initStudioTheme } from "./js/studio.js?v=191";

let navigationRevision = 0;
let notificationRef = takeNotificationRef(window);
function navigate(name) {
  if (!state.bootstrap) return;
  const allowedViews = new Set(["home", "items", "operations", "delivery", "analytics", "tools", "wallet", "crm", "competitors", "plugins", "account"]);
  const target = allowedViews.has(name) ? name : "home";
  navigationRevision++;
  setActiveNav(target);
  view.setAttribute("aria-busy", "false");
  if (target === "home") renderHome();
  else if (target === "items") renderItems();
  else if (target === "operations") renderOperations();
  else if (target === "delivery") renderDelivery();
  else if (target === "analytics") renderAnalytics();
  else if (target === "tools") renderTools();
  else if (target === "wallet") renderWallet();
  else if (target === "crm") renderCrm();
  else if (target === "competitors") renderCompetitors();
  else if (target === "plugins") renderPlugins();
  else renderAccount();
  if (window.matchMedia && window.matchMedia("(max-width: 760px)").matches) {
    window.scrollTo({ top: 0, behavior: "auto" });
  }
}
let bootstrapRequest = 0;
async function bootstrap() {
  const request = ++bootstrapRequest;
  if (!initData) {
    view.innerHTML = `${pageHeader("Вход в панель", "Откройте панель в Telegram", "Рабочее пространство доступно только через Mini App вашего бота.")}<div class="error-panel">Не вводите Telegram ID вручную. Откройте чат Playerok Assistant и нажмите кнопку «Открыть панель».</div>`;
    view.setAttribute("aria-busy", "false");
    return;
  }
  try {
    const data = await api("/api/bootstrap");
    if (request !== bootstrapRequest) return;
    applyBootstrap(data);
    updateWorkspaceChrome();
    navigate(state.active);
    if (notificationRef) {
      const ref = notificationRef;
      notificationRef = null;
      const revision = navigationRevision;
      await loadNotificationTarget(ref, api,
        () => request === bootstrapRequest && revision === navigationRevision,
        html => view.insertAdjacentHTML("afterbegin", html));
    }
  } catch (error) { if (request === bootstrapRequest) showError(view, error.message); }
}
document.querySelectorAll("[data-view]").forEach((button) => button.addEventListener("click", () => navigate(button.dataset.view)));
const moreToggle = document.querySelector("[data-more-toggle]");
if (moreToggle) moreToggle.addEventListener("click", () => {
  toggleMoreMenu();
  if (state.moreOpen) document.querySelector("[data-more-close]")?.focus();
});
document.querySelector("[data-more-close]")?.addEventListener("click", closeMoreMenu);
document.getElementById("more-backdrop")?.addEventListener("click", closeMoreMenu);
document.querySelector("[data-home-link]")?.addEventListener("click", (event) => { event.preventDefault(); navigate("home"); });
document.addEventListener("keydown", (event) => {
  if (!state.moreOpen) return;
  if (event.key === "Escape") { closeMoreMenu(); return; }
  if (event.key !== "Tab") return;
  const menu = document.getElementById("more-menu");
  const controls = Array.from(menu.querySelectorAll("button:not([disabled]):not([hidden])"));
  const first = controls[0], last = controls[controls.length - 1];
  if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last?.focus(); }
  else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first?.focus(); }
});
// Ядро вызывает эти действия через реестр: переключение аккаунта перезагружает панель,
// быстрые ссылки идут через тот же navigate().
registerAppAction("bootstrap", () => bootstrap());
registerAppAction("navigate", (name) => navigate(name));

// Кнопка «Повторить» в сообщении об ошибке перерисовывает активный экран.
registerRetry("items", loadItems);
registerRetry("operations", renderOperations);
registerRetry("analytics", loadAnalytics);
registerRetry("delivery", loadDelivery);
registerRetry("competitors", loadCompetitors);
registerRetry("plugins", renderPlugins);
registerRetry("crm", renderCrm);
registerRetry("tools", renderTools);
registerRetry("*", bootstrap);
initStudioTheme();
initStudioSelects(view);
bootstrap();
