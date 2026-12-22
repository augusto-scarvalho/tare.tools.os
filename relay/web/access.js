'use strict';

(() => {
  const alternate = $('alternate');
  let timer, disconnected = false;

  function offer(origin) {
    if (!origin || !disconnected || document.hidden) return;
    const pair = chat?.protection;
    const link = origin + '/?alternate=1' + (pair && origin === 'https://' + pair.to ? '#standby=' + pair.pair : '');
    // Never abandon a composer, file selection or unacknowledged request, even in another chat.
    const dirty = sending || retry || $('prompt').value || $('upload').files.length || contextFiles.length ||
      [...drafts.values()].some(([text, files, pending, selected]) =>
        text || files?.length || pending || selected?.length);
    if (!dirty) return location.replace(link);
    alternate.textContent = 'Keep draft here · Open ' + new URL(origin).hostname.split('.')[0] + ' in a new tab';
    alternate.onclick = () => window.open(link, '_blank', 'noopener,noreferrer');
    alternate.hidden = false;
  }

  async function check() {
    if (!disconnected) return;
    timer = setTimeout(check, 15000);
    if (document.hidden || !navigator.onLine) return;
    const registration = await navigator.serviceWorker.getRegistration();
    if (!registration?.active || !disconnected) return;
    const channel = new MessageChannel();
    channel.port1.onmessage = event => { channel.port1.close(); offer(event.data); };
    registration.active.postMessage({type: 'alternate', preferred: chat?.protection?.to}, [channel.port2]);
  }

  window.hostAccess = connected => {
    if (!('serviceWorker' in navigator) || !config || disconnected === !connected) return;
    disconnected = !connected;
    clearTimeout(timer);
    alternate.hidden = true;
    if (disconnected) timer = setTimeout(check, 6000);
  };
})();
