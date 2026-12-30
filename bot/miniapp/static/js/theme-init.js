/* Set theme before first paint; local preference, no account data. */
try {
  document.documentElement.dataset.theme = window.localStorage.getItem("pa.miniapp.theme") === "light" ? "light" : "dark";
} catch (_) {
  if (document.documentElement) document.documentElement.dataset.theme = "dark";
}
