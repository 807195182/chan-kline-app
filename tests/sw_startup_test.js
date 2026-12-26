const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const root = path.join(__dirname, '..');
const swSource = fs.readFileSync(path.join(root, 'sw.js'), 'utf8');
const html = fs.readFileSync(path.join(root, 'kline.html'), 'utf8');

function makeResponse(body, status = 200) {
  return { body, status, statusText: status === 200 ? 'OK' : 'Not Found', ok: status >= 200 && status < 300,
    type: 'basic', clone() { return makeResponse(body, status); } };
}

async function run() {
  const listeners = {};
  const cacheEntries = new Map();
  const browserEntries = new Map();
  const server = new Map([['/app.js', { body: 'v-prev-app', etag: 'v-prev', status: 200 }]]);
  const stats = { full: 0, notModified: 0 };
  let online = true;
  const caches = {
    async open() {
      return { async put(req, res) { cacheEntries.set(req.url, res.clone()); } };
    },
    async match(req) { return cacheEntries.get(req.url) || null; },
    async keys() { return ['chan-kline-v278']; },
    async delete() { return true; },
  };
  const self = {
    location: { href: 'https://app.test/sw.js?v=v278', origin: 'https://app.test' },
    clients: { async claim() {}, async matchAll() { return []; } },
    addEventListener(name, fn) { listeners[name] = fn; },
    skipWaiting() {},
  };
  const httpFetch = async (req, init) => {
    assert.strictEqual(init, undefined, 'SW must leave browser HTTP cache validation enabled');
    if (!online) throw new Error('offline');
    const url = new URL(req.url);
    const latest = server.get(url.pathname) || { status: 404, body: 'missing', etag: 'missing' };
    const prior = browserEntries.get(url.href);
    if (prior && prior.etag === latest.etag && latest.status === 200) {
      stats.notModified++;
      return makeResponse(prior.body);
    }
    if (latest.status === 200) stats.full++;
    browserEntries.set(url.href, { etag: latest.etag, body: latest.body });
    return makeResponse(latest.body, latest.status);
  };
  const context = { self, caches, fetch: httpFetch, URL, Headers, Response };
  vm.runInNewContext(swSource, context, { filename: 'sw.js' });
  const request = (url, mode = 'cors') => ({ url: 'https://app.test' + url, method: 'GET', mode });
  const fetchThroughWorker = async req => {
    let responsePromise = null;
    listeners.fetch({ request: req, respondWith(promise) { responsePromise = promise; } });
    return responsePromise ? responsePromise : null;
  };

  const first = await fetchThroughWorker(request('/app.js'));
  assert.strictEqual(first.body, 'v-prev-app');
  await new Promise(resolve => setImmediate(resolve));
  const second = await fetchThroughWorker(request('/app.js'));
  assert.strictEqual(second.body, 'v-prev-app');
  assert.deepStrictEqual(stats, { full: 1, notModified: 1 });

  server.set('/app.js', { body: 'v280-app', etag: 'v280', status: 200 });
  const updated = await fetchThroughWorker(request('/app.js'));
  assert.strictEqual(updated.body, 'v280-app');
  assert.strictEqual(stats.full, 2);

  online = false;
  const offline = await fetchThroughWorker(request('/app.js'));
  assert.strictEqual(offline.body, 'v280-app');
  assert.strictEqual(await fetchThroughWorker(request('/api/kline')), null);

  const scripts = [...html.matchAll(/<script\b[^>]*\bsrc="\.\/(chan|strategy|app)\.js"[^>]*>/g)];
  assert.deepStrictEqual(scripts.map(m => m[1]), ['chan', 'strategy', 'app']);
  assert(scripts.every(m => /\bdefer\b/.test(m[0]) && !/\basync\b/.test(m[0])));
  assert(html.indexOf('id="embed-data" type="application/json"') > scripts[2].index,
    '#embed-data must remain after the deferred scripts and be present before they execute');
  assert(/stale = keys\.filter\(k => k !== CACHE\)/.test(swSource));
  console.log('SW revalidation/update/offline and deferred script order passed');
}

run().catch(err => { console.error(err); process.exitCode = 1; });
