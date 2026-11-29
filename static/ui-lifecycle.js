(() => {
  let tab = document.body.dataset.uiTab;
  if (!tab) return;

  function sendPresence(open) {
    const path = '/api/system/ui-tab';
    const body = JSON.stringify({tab, open});
    if (!open && navigator.sendBeacon?.(path, new Blob([body], {type: 'application/json'}))) return;
    fetch(path, {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body,
      keepalive: true,
    }).catch(() => {});
  }

  window.addEventListener('pagehide', () => sendPresence(false));
  window.addEventListener('pageshow', event => {
    if (!event.persisted) return;
    tab = crypto.randomUUID().replaceAll('-', '');
    sendPresence(true);
  });
})();
