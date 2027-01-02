/* Service Worker exclusivo do Minerva Remote (escopo isolado /minerva-remote/). */
const CACHE_NAME = 'minerva-remote-v1';
const SHELL_ASSETS = [
  '/minerva-remote/',
  '/minerva-remote/styles.css',
  '/minerva-remote/app.js',
  '/minerva-remote/manifest.webmanifest',
  '/minerva-remote/icons/icon-192.png',
  '/minerva-remote/icons/icon-512.png',
  '/minerva-remote/icons/icon-maskable-512.png',
];

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME)
      .then((cache) => cache.addAll(SHELL_ASSETS))
      .then(() => self.skipWaiting())
      .catch(() => self.skipWaiting())
  );
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k.startsWith('minerva-remote-') && k !== CACHE_NAME).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', (event) => {
  const req = event.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;
  if (!url.pathname.startsWith('/minerva-remote/')) return;
  if (url.pathname.startsWith('/minerva-remote/api/')) return;
  if (url.searchParams.has('remote_token')) return;

  // Network-first para HTML/JS/CSS garantir sempre a versão mais recente; cache como fallback offline
  event.respondWith(
    fetch(req)
      .then((res) => {
        if (res && res.ok && res.type === 'basic') {
          const clone = res.clone();
          caches.open(CACHE_NAME).then((cache) => cache.put(req, clone)).catch(() => {});
        }
        return res;
      })
      .catch(() => caches.match(req).then((cached) => cached || caches.match('/minerva-remote/')))
  );
});
