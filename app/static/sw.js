// Seule la page d'indisponibilité est conservée. Les ventes exigent le serveur.
const CACHE = 'mkm-v6-online';
const INDISPONIBLE = '/static/hors-ligne.html';
self.addEventListener('install', e => e.waitUntil((async () => {
    const cache = await caches.open(CACHE);
    await cache.addAll([INDISPONIBLE, '/static/icones/icone-192.png']);
    await self.skipWaiting();
})()));
self.addEventListener('activate', e => e.waitUntil((async () => {
    for (const nom of await caches.keys()) {
        if (nom.startsWith('mkm-v') && nom !== CACHE) await caches.delete(nom);
    }
    await self.clients.claim();
    for (const page of await self.clients.matchAll({type:'window'})) {
        if (new URL(page.url).pathname === '/static/autonome.html') {
            await page.navigate('/static/archives-caisse.html');
        }
    }
})()));
self.addEventListener('fetch', e => {
    const req = e.request;
    const url = new URL(req.url);
    if (req.method !== 'GET' || url.origin !== self.location.origin) return;
    if (req.mode === 'navigate') {
        e.respondWith(fetch(req).catch(() => caches.open(CACHE).then(c => c.match(INDISPONIBLE))));
    } else if (url.pathname === '/static/icones/icone-192.png') {
        e.respondWith(caches.open(CACHE).then(async c => await c.match(url.pathname) || fetch(req)));
    }
});
