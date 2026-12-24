(() => {
  // frontend/workbench/app/shared/runtime/theme.js
  var listeners = [];
  var current;
  var storageWriteFailed = false;
  var valid = (value) => value === "light" || value === "dark";
  function read() {
    try {
      const stored = localStorage.getItem("aps_theme");
      if (valid(stored)) return stored;
      const cookie = document.cookie.match(/(?:^|;\s*)aps_theme=(light|dark)(?:;|$)/);
      if (cookie) return cookie[1];
      return current !== void 0 ? current : "light";
    } catch (_) {
      return current !== void 0 ? current : "light";
    }
  }
  function notify() {
    listeners.forEach((listener) => {
      listener({ theme: current });
    });
  }
  function refresh() {
    if (storageWriteFailed && current !== void 0) return;
    const next = read();
    if (next === current) return;
    current = next;
    document.documentElement.setAttribute("data-theme", current);
    notify();
  }

  // frontend/workbench/app/theme.js
  refresh();
})();
