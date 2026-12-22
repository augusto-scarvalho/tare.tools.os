// Never cache authenticated pages, messages or API responses.
self.addEventListener('notificationclick', event => {
  event.notification.close();
  event.waitUntil(clients.matchAll({type: 'window', includeUncontrolled: true}).then(windows =>
    windows.length ? windows[0].focus() : clients.openWindow('/')));
});

// Persist only verified origins, never tokens, project names, selection or drafts.
const peersKey = '/alternate-origins';
async function discover() {
  const response = await fetch('/nodes', {redirect:'error', cache:'no-store'});
  if (!response.ok) return;
  const nodes = await response.json();
  const origins = nodes.filter(row => row.status === 'ready' && row.url).map(row => new URL(row.url).origin);
  const store = await caches.open('tare-access');
  await store.put(peersKey, new Response(JSON.stringify(origins)));
}

async function probe(origin) {
  try {
    const response = await fetch(origin + '/web-info', {redirect:'error', credentials:'omit',
      referrerPolicy:'no-referrer', cache:'no-store', signal:AbortSignal.timeout(3000)});
    if (response.ok) {
      const info = await response.json();
      return info.service === 'tare-web' && info.version === 1;
    }
    return [502,503,504].includes(response.status) ? null : false;
  } catch { return null; }
}

async function alternate(preferred) {
  const cached = await (await caches.open('tare-access')).match(peersKey);
  if (!cached) return;
  const origins = await cached.json();
  const suffix = self.location.hostname.split('.').slice(1).join('.');
  for (const origin of origins.sort((a,b) => Number(b === 'https://'+preferred)-Number(a === 'https://'+preferred))) {
    const url = new URL(origin);
    if (url.origin === origin && url.protocol === 'https:' && ['', '8443'].includes(url.port)
        && url.hostname.split('.').slice(1).join('.') === suffix && suffix.endsWith('.ts.net')
        && url.hostname !== self.location.hostname && await probe(origin)) return origin;
  }
}

self.addEventListener('message', event => {
  if (event.data?.type === 'discover') event.waitUntil(discover().catch(() => {}));
  if (event.data?.type === 'alternate' && event.ports.length) event.waitUntil((async () => {
    const down = await probe(self.location.origin) === null;
    event.ports[0].postMessage(down ? await alternate(event.data.preferred) : null);
  })());
});

self.addEventListener('fetch', event => {
  const request = event.request, url = new URL(request.url);
  if (request.mode !== 'navigate' || request.method !== 'GET' || url.origin !== self.location.origin ||
      url.pathname !== '/' || url.search) return;
  event.respondWith((async () => {
    let page;
    try { page = await fetch(request, {signal:AbortSignal.timeout(8000)}); } catch {}
    if (page && ![502,503,504].includes(page.status)) return page;
    const origin = await alternate();
    if (origin) return Response.redirect(origin+'/?alternate=1', 302);
    return page || new Response('Host unavailable. Reconnect to Tailscale or open another TARE link.', {status:503});
  })());
});
