import { closeMoreMenu, state, toggleMoreMenu } from "./core.js?v=266";

export function bindMoreMenu() {
  const toggle = document.querySelector("[data-more-toggle]");
  const close = document.querySelector("[data-more-close]");
  const menu = document.getElementById("more-menu");
  const backdrop = document.getElementById("more-backdrop");
  if (!toggle || !close || !menu) return () => {};
  const mobile = window.matchMedia?.("(max-width: 760px)");
  const background = document.querySelectorAll(".topbar, .workspace-layout, .bottom-nav");
  menu.inert = true;
  let focusFrame;

  function dismiss() {
    if (!menu.classList.contains("open")) return;
    if (focusFrame !== undefined) window.cancelAnimationFrame(focusFrame);
    menu.inert = true;
    background.forEach(region => { region.inert = false; });
    closeMoreMenu();
  }

  toggle.addEventListener("click", () => {
    if (mobile?.matches === false || state.moreOpen) return;
    toggleMoreMenu(true);
    backdrop?.setAttribute("aria-hidden", "true");
    menu.inert = false;
    background.forEach(region => { region.inert = true; });
    const focusDeadline = performance.now() + 500;
    function focusClose() {
      if (!state.moreOpen || menu.contains(document.activeElement)) return;
      close.focus({ preventScroll: true });
      if (document.activeElement !== close && performance.now() < focusDeadline) {
        focusFrame = window.requestAnimationFrame(focusClose);
      }
    }
    focusClose();
  });
  close.addEventListener("click", dismiss);
  backdrop?.addEventListener("click", dismiss);

  function onViewportChange(event) {
    if (event.matches || !state.moreOpen) return;
    dismiss();
    const target = document.querySelector(".sidebar-link.active:not([hidden])")
      || document.querySelector("[data-home-link]");
    target?.focus({ preventScroll: true });
  }
  if (mobile?.addEventListener) mobile.addEventListener("change", onViewportChange);
  else mobile?.addListener?.(onViewportChange);

  document.addEventListener("keydown", event => {
    if (!state.moreOpen) return;
    if (event.key === "Escape") {
      event.preventDefault();
      dismiss();
      return;
    }
    if (event.key !== "Tab") return;
    const controls = menu.querySelectorAll("button:not([disabled]):not([hidden])");
    const first = controls[0], last = controls[controls.length - 1];
    const focused = document.activeElement;
    if (!menu.contains(focused) || focused === (event.shiftKey ? first : last)) {
      event.preventDefault();
      (event.shiftKey ? last : first)?.focus();
    }
  });
  return dismiss;
}
