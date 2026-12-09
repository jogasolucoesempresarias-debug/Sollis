// Service worker do app do vendedor: guarda a "casca" do app para abrir sem sinal.
// Os dados (carteira, catálogo, pedidos) o próprio app guarda no aparelho; o envio sem sinal
// também é do app (fila). Aqui só a casca: rede primeiro, cópia local se não houver rede.
const CACHE = 'vendas-v8';   // v8: plano de ação do cliente no celular (plano-cliente.js na casca)
const CASCA = ['/vendas/', '/vendas/manifest.webmanifest', '/vendas/icone-192.png', '/vendas/icone-512.png', '/static/tema.css', '/static/plano-cliente.js'];

self.addEventListener('install', ev => {
  ev.waitUntil(caches.open(CACHE).then(c => c.addAll(CASCA)).then(() => self.skipWaiting()));
});

self.addEventListener('activate', ev => {
  ev.waitUntil(caches.keys().then(ks => Promise.all(ks.filter(k => k !== CACHE).map(k => caches.delete(k))))
    .then(() => self.clients.claim()));
});

self.addEventListener('fetch', ev => {
  const url = new URL(ev.request.url);
  if (ev.request.method !== 'GET' || url.origin !== location.origin || !(url.pathname.startsWith('/vendas') || CASCA.includes(url.pathname))) return;
  ev.respondWith(fetch(ev.request).then(r => {
    if (r.ok) { const cp = r.clone(); caches.open(CACHE).then(c => c.put(ev.request, cp)); }
    return r;
  }).catch(() => caches.match(ev.request).then(r => r || caches.match('/vendas/'))));
});
