/* ============================================================
   sw.js — Service Worker（只为「能装成应用 + 断网还能看」）
   ------------------------------------------------------------
   策略：**网络优先，缓存只做兜底**。
   这里刻意不做预缓存、不做 stale-while-revalidate：
   这套页面改得很勤（app.js + chan.js 两万多行），任何「先给旧的再后台更新」
   都会让人看到上一版的行为，然后怀疑改动没生效。所以只要在线，
   永远拿磁盘上最新的那份。

   /api/ 一律不碰：行情是实时数据，缓存下来的 K 线比没有更糟。

   只在 https 或 localhost 下才会被注册（浏览器规定），
   内网 http://<局域网IP> 的页面里 navigator.serviceWorker 根本不存在，
   那时 register 会静默失败，不影响页面本身。
   ============================================================ */
const SW_VER = new URL(self.location.href).searchParams.get('v') || 'v1';
const CACHE = 'chan-kline-' + SW_VER;

self.addEventListener('install', () => {
  // 新版本立刻接管，不等旧页面关掉：装到桌面后没有地址栏，
  // 等用户「关掉所有标签」是不现实的。
  self.skipWaiting();
});

self.addEventListener('activate', event => {
  event.waitUntil((async () => {
    const keys = await caches.keys();
    // 旧版壳可能用任意缓存名（v66 时代就有），同源只此一个应用：除当前版本外全部清掉
    const stale = keys.filter(k => k !== CACHE);
    await Promise.all(stale.map(k => caches.delete(k)));
    await self.clients.claim();
    // 若替掉过旧 SW，旧页面仍停在内存里的旧 DOM/旧 JS（无地址栏的 PWA 不会自己刷新）：
    // 强制所有窗口重新导航，经本 SW 网络优先拿最新 HTML/JS。
    if (stale.length) {
      try {
        const wins = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
        await Promise.all(wins.map(c => {
          try {
            if (c.url && c.url.indexOf(self.location.origin + '/') === 0) return c.navigate(c.url).catch(() => {});
          } catch (e) {}
          return null;
        }));
      } catch (e) {}
    }
  })());
});

self.addEventListener('fetch', event => {
  const req = event.request;
  if (req.method !== 'GET') return;
  let url;
  try { url = new URL(req.url); } catch (e) { return; }
  // 只接管同源静态资源；行情接口和跨域源（腾讯/新浪/东财）保持直连
  if (url.origin !== self.location.origin) return;
  if (url.pathname.indexOf('/api/') === 0) return;

  event.respondWith((async () => {
    try {
      const res = await fetch(req, { cache: 'no-store' });
      // 200 才写缓存：404/500 存下来会把错误固化到断网时
      if (res && res.ok && res.type === 'basic') {
        const copy = res.clone();
        caches.open(CACHE).then(c => c.put(req, copy)).catch(() => {});
      }
      return res;
    } catch (err) {
      const hit = await caches.match(req, { ignoreSearch: true });
      if (hit) {
        // 离线兜底：明确标出这是缓存旧壳（避免把旧版本当成当前版本），联网后自动重载
        if (req.mode === 'navigate') {
          try {
            const ct = hit.headers.get('Content-Type') || '';
            if (ct.indexOf('text/html') >= 0) {
              let html = await hit.text();
              const tip = '<script>(function(){function b(){if(document.getElementById("__swOfflineTip"))return;'
                + 'var d=document.createElement("div");d.id="__swOfflineTip";'
                + 'd.textContent="离线缓存页面，可能不是最新版本 · 点此重试";'
                + 'd.style.cssText="position:fixed;left:50%;top:calc(env(safe-area-inset-top,0px) + 6px);transform:translateX(-50%);z-index:2147483647;padding:6px 12px;border-radius:8px;background:#7a4a1f;color:#fff;font:12px/1.5 sans-serif;box-shadow:0 4px 12px rgba(0,0,0,.35);cursor:pointer";'
                + 'd.onclick=function(){location.reload();};document.body.appendChild(d);}'
                + 'if(document.body)b();else document.addEventListener("DOMContentLoaded",b);'
                + 'window.addEventListener("online",function(){location.reload();});})();</script>';
              const i = html.lastIndexOf('</body>');
              html = i >= 0 ? html.slice(0, i) + tip + html.slice(i) : html + tip;
              const h = new Headers(hit.headers);
              h.delete('content-length');
              h.delete('content-encoding');
              return new Response(html, { status: hit.status, statusText: hit.statusText, headers: h });
            }
          } catch (e) {}
        }
        return hit;
      }
      throw err;
    }
  })());
});
