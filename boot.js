/* ============================================================
   boot.js — 首帧关键脚本（两段，勿并入 app.js）
   ------------------------------------------------------------
   ① 全局异常兜底：渲染失败 / 网络异常 / 未处理的 Promise 不再静默。
   ② 主题首帧：读取 chan.theme，在样式生效前定好 data-theme，避免亮暗闪屏。
   两段都必须在 <link rel="stylesheet"> 之前同步执行，所以单独成一个文件、放在 head。
   ============================================================ */

/* 全局异常兜底：渲染失败 / 网络异常 / 未处理的 Promise 不再静默 */
(function () {
  var lastMsg = '', lastAt = 0;
  function toast(msg) {
    try {
      var el = document.getElementById('__chanErr');
      if (!el) {
        el = document.createElement('div');
        el.id = '__chanErr';
        el.setAttribute('role', 'alert');
        el.style.cssText = 'position:fixed;left:50%;top:calc(env(safe-area-inset-top,0px) + 8px);transform:translateX(-50%);z-index:2147483647;max-width:90vw;padding:8px 12px;border-radius:8px;background:#7a1f1f;color:#fff;font:12px/1.5 -apple-system,BlinkMacSystemFont,sans-serif;box-shadow:0 4px 16px rgba(0,0,0,.35);cursor:pointer';
        el.addEventListener('click', function () { el.remove(); });
        (document.body || document.documentElement).appendChild(el);
      }
      el.textContent = msg;
    } catch (e) {}
  }
  function report(label, e) {
    var m = label + '：' + (((e && e.message) || (e && e.reason && e.reason.message)) || String(e || '未知'));
    // 2026-12-14：原来只报 message，toast 里没有行号，排查全靠猜。这里补抓异常栈里
    // 第一条本站脚本帧（app.js / chan.js / strategy.js），并留一份在 localStorage。
    var err = (e && (e.error || e.reason)) || e, stack = '';
    try { stack = (err && err.stack) ? String(err.stack) : ''; } catch (_) {}
    try {
      var ls = stack.split('\n'), fr = '';
      for (var i = 1; i < ls.length; i++) {
        if (/app\.js|chan\.js|strategy\.js/.test(ls[i])) {
          fr = ls[i].trim().replace(/^at\s*/, '').replace(/https?:\/\/[^/]+\//g, '');
          break;
        }
      }
      if (fr) m += ' @ ' + fr.slice(0, 80);
      if (stack) { try { localStorage.setItem('chan:lastErr', m + '\n' + stack); } catch (_) {} }
    } catch (_) {}
    window.__chanLastErr = m;
    try { console.error('[缠论K线]', m, e); } catch (_) {}
    var now = Date.now();
    if (m !== lastMsg || now - lastAt > 20000) { lastMsg = m; lastAt = now; toast(m.slice(0, 180) + '（点此关闭）'); }
  }
  window.__chanReport = report;
  window.addEventListener('error', function (e) {
    var t = e && e.target;
    if (t && t !== window && t.tagName && /^(SCRIPT|LINK|IMG|IFRAME)$/i.test(t.tagName)) {
      try { console.warn('[资源加载失败]', t.src || t.href || ''); } catch (_) {}
      return;
    }
    report('页面异常', e);
  }, true);
  window.addEventListener('unhandledrejection', function (e) {
    report('请求或处理失败', e && e.reason);
  });
})();


/* ============================================================
   ↑ 异常兜底 / ↓ 主题首帧
   ============================================================ */

/* 主题首帧：手动偏好优先，否则跟随系统；放在样式前避免闪屏 */
(function(){
  try {
    var p = localStorage.getItem('chan.theme') || 'auto';
    var light = !!(window.matchMedia && matchMedia('(prefers-color-scheme: light)').matches);
    document.documentElement.dataset.theme = p === 'auto' ? (light ? 'light' : 'dark') : p;
  } catch (e) { document.documentElement.dataset.theme = 'dark'; }
})();
