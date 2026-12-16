const CACHE_PREFIX = "weather-calendar-pwa-";
const CACHE_NAME = CACHE_PREFIX + "v6";
const APP_SHELL = [
  "/app",
  "/app.css",
  "/app.js",
  "/manifest.webmanifest",
  "/favicon.ico",
  "/icons/weathercal-icon-48.png",
  "/icons/weathercal-icon-192.png",
  "/icons/weathercal-icon-512.png",
  "/icons/weathercal-icon.svg"
];

self.addEventListener("install", event => {
  event.waitUntil(
    caches.open(CACHE_NAME)
      .then(cache => cache.addAll(APP_SHELL))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", event => {
  event.waitUntil(
    caches.keys().then(names => Promise.all(
      names
        .filter(name => name.startsWith(CACHE_PREFIX) && name !== CACHE_NAME)
        .map(name => caches.delete(name))
    )).then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", event => {
  const request = event.request;
  const url = new URL(request.url);

  // Let the browser handle HTTP authentication challenges on /status.
  // Even a pass-through respondWith(fetch(...)) can suppress the login prompt.
  if (request.method !== "GET" || url.origin !== self.location.origin ||
      !APP_SHELL.includes(url.pathname) || url.search) {
    return;
  }

  event.respondWith(
    caches.match(request, { cacheName: CACHE_NAME }).then(cached => cached || fetch(request))
  );
});
