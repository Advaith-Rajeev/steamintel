// SteamIntel's service worker. It only exists so browsers offer "Install SteamIntel" (to run it in its own
// app window); it caches nothing, so every request still goes to the server as usual.
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', event => event.waitUntil(self.clients.claim()));
self.addEventListener('fetch', () => {});
