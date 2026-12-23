/* tools/tzzb_mcp.js — 同花顺投资账本 MCP 传输适配（复用 WorkBuddy 已授权的 TZZB 连接与凭据库）
 *
 * 只做三件事：读取/刷新 WorkBuddy 连接器凭据（同一份 AES-256-GCM 加密文件，轮换后原位回写，
 * 不另存 token）、按 OAuth 2.1 bearer 调 https://tzzb.10jqka.com.cn/mcp 的 tools/call、
 * 输出一行 JSON 给 server.py（stdin 传 {op,...}）。
 *
 * 用法：node tools/tzzb_mcp.js < accounts | money | token >
 * 凭据目录默认 ~/.workbuddy/connectors/<userId>/（含 .credentials.v3.json + .master.key）；
 * 可用环境变量 TZZB_CRED_DIR 指定其它目录（测试/多用户）。
 */
'use strict';
const fs = require('fs');
const os = require('os');
const path = require('path');
const crypto = require('crypto');

const MCP_URL = 'https://tzzb.10jqka.com.cn/mcp';
const TOKEN_URL = 'https://tzzb.10jqka.com.cn/oauth2/token';
const HKDF_INFO = Buffer.from('workbuddy-oauth-credentials-v1', 'utf8');
const USER_AGENT = 'chan-kline-app/1.0 (tzzb-mcp adapter)';
const CHUNK_DAYS = 7;            // queryMoneyHistory 按 7 天窗口分批，兼容接口区间限制
const MAX_PAGES = 30;
const CALL_TIMEOUT_MS = 20000;

function credDir() {
  const env = (process.env.TZZB_CRED_DIR || '').trim();
  if (env) return env;
  const base = path.join(os.homedir(), '.workbuddy', 'connectors');
  let best = '';
  try {
    for (const name of fs.readdirSync(base)) {
      const d = path.join(base, name);
      const f = path.join(d, '.credentials.v3.json');
      if (!fs.existsSync(f) || !fs.existsSync(path.join(d, '.master.key'))) continue;
      try {
        const cr = JSON.parse(fs.readFileSync(f, 'utf8'));
        if (cr.mcpOAuth && Object.keys(cr.mcpOAuth).some(k => k.startsWith('TZZB|'))) {
          const mt = fs.statSync(f).mtimeMs || 0;
          if (!best || mt > best.mt) best = { d, mt };
        }
      } catch (e) { /* 跳过坏文件 */ }
    }
  } catch (e) { return ''; }
  return best ? best.d : '';
}

function decryptEnv(aesKey, userId, slot, env, field) {
  const d = crypto.createDecipheriv('aes-256-gcm', aesKey, Buffer.from(env.iv, 'base64'));
  d.setAAD(Buffer.from(userId + '|' + slot + '|' + field, 'utf8'));
  d.setAuthTag(Buffer.from(env.tag, 'base64'));
  return Buffer.concat([d.update(Buffer.from(env.ct, 'base64')), d.final()]).toString('utf8');
}

function encryptEnv(aesKey, userId, slot, value, field) {
  const iv = crypto.randomBytes(12);
  const c = crypto.createCipheriv('aes-256-gcm', aesKey, iv);
  c.setAAD(Buffer.from(userId + '|' + slot + '|' + field, 'utf8'));
  const ct = Buffer.concat([c.update(String(value), 'utf8'), c.final()]);
  return { iv: iv.toString('base64'), tag: c.getAuthTag().toString('base64'), ct: ct.toString('base64') };
}

function loadCred() {
  const dir = credDir();
  if (!dir) return { error: '未找到同花顺投资账本授权（WorkBuddy 连接器 TZZB 未连接或凭据不存在）' };
  const file = path.join(dir, '.credentials.v3.json');
  const mf = path.join(dir, '.master.key');
  let cr, raw;
  try {
    raw = fs.readFileSync(file, 'utf8');
    cr = JSON.parse(raw);
  } catch (e) { return { error: '读取 TZZB 授权失败：' + e.message }; }
  const userId = path.basename(dir);
  const master = (() => { try { return fs.readFileSync(mf); } catch (e) { return null; } })();
  if (!master || master.length !== 32) return { error: 'TZZB 授权密钥文件缺失或格式不符' };
  const salt = Buffer.from((cr.encryption && cr.encryption.salt) || '', 'base64');
  if (!salt.length) return { error: 'TZZB 授权文件缺少加密头' };
  let aesKey;
  try {
    aesKey = Buffer.from(crypto.hkdfSync('sha256', Buffer.concat([master, Buffer.from(userId, 'utf8')]),
      salt, HKDF_INFO, 32));
  } catch (e) { return { error: 'TZZB 授权密钥推导失败' }; }
  const slot = Object.keys(cr.mcpOAuth || {}).find(k => k.startsWith('TZZB|'));
  if (!slot) return { error: 'TZZB 未授权：凭据库中无 TZZB 记录' };
  const st = cr.mcpOAuth[slot] || {};
  const out = { dir, file, userId, aesKey, slot, scope: st.scope || '', expiresAt: +st.expiresAt || 0,
    clientId: (cr.mcpClientInfo && cr.mcpClientInfo[slot] && cr.mcpClientInfo[slot].client_id) || '',
    tokenType: st.tokenType || 'Bearer' };
  try {
    if (st.accessToken) out.accessToken = decryptEnv(aesKey, userId, slot, st.accessToken, 'accessToken');
    if (st.refreshToken) out.refreshToken = decryptEnv(aesKey, userId, slot, st.refreshToken, 'refreshToken');
  } catch (e) { return { error: 'TZZB 令牌解密失败（需在 WorkBuddy 连接器重连 TZZB）' }; }
  return out;
}

// 轮换后的令牌原位写回同一凭据文件（保持 WorkBuddy 自己的刷新链不断）；失败不抛，只作提示
function persistTokens(cred, access, refresh, expiresIn) {
  try {
    const cur = JSON.parse(fs.readFileSync(cred.file, 'utf8'));
    const st = cur.mcpOAuth && cur.mcpOAuth[cred.slot];
    if (!st) return false;
    st.accessToken = encryptEnv(cred.aesKey, cred.userId, cred.slot, access, 'accessToken');
    if (refresh) st.refreshToken = encryptEnv(cred.aesKey, cred.userId, cred.slot, refresh, 'refreshToken');
    st.expiresAt = Date.now() + Math.max(0, +expiresIn || 0) * 1000;
    const tmp = cred.file + '.tmp-' + process.pid;
    fs.writeFileSync(tmp, JSON.stringify(cur), { mode: 0o600 });
    fs.renameSync(tmp, cred.file);
    return true;
  } catch (e) { return false; }
}

async function refreshToken(cred) {
  if (!cred.refreshToken || !cred.clientId) {
    return { error: '同花顺授权已失效且缺少 refresh_token/client_id，请在 WorkBuddy 连接器重连 TZZB' };
  }
  let r, j;
  try {
    r = await fetch(TOKEN_URL, {
      method: 'POST', signal: AbortSignal.timeout(CALL_TIMEOUT_MS),
      headers: { 'Content-Type': 'application/x-www-form-urlencoded', 'Accept': 'application/json', 'User-Agent': USER_AGENT },
      body: new URLSearchParams({ grant_type: 'refresh_token', refresh_token: cred.refreshToken, client_id: cred.clientId }).toString(),
    });
    j = await r.json().catch(() => ({}));
  } catch (e) {
    return { error: '刷新同花顺授权超时/网络失败：' + (e && e.message || e) };
  }
  if (!r.ok || !j.access_token) {
    return { error: '同花顺授权失效（' + (j.error || ('HTTP ' + r.status)) + '），请在 WorkBuddy 连接器重连 TZZB' };
  }
  cred.accessToken = j.access_token;
  if (j.refresh_token) cred.refreshToken = j.refresh_token;
  cred.expiresAt = Date.now() + (+j.expires_in || 0) * 1000;
  if (j.scope) cred.scope = j.scope;
  const saved = persistTokens(cred, j.access_token, j.refresh_token || '', j.expires_in || 0);
  return { ok: true, saved };
}

function parseMcpBody(text) {
  const raw = String(text || '').trim();
  if (!raw) return null;
  try { return JSON.parse(raw); } catch (e) {}
  for (const line of raw.split(/\r?\n/)) {
    if (line.startsWith('data: ')) {
      try { return JSON.parse(line.slice(6)); } catch (e) {}
    }
  }
  return null;
}

async function rawMcp(cred, body) {
  let r;
  try {
    r = await fetch(MCP_URL, {
      method: 'POST', signal: AbortSignal.timeout(CALL_TIMEOUT_MS),
      headers: { 'Content-Type': 'application/json', 'Accept': 'application/json, text/event-stream',
        'Authorization': cred.tokenType + ' ' + cred.accessToken, 'User-Agent': USER_AGENT },
      body: JSON.stringify(body),
    });
  } catch (e) {
    return { status: 0, error: '同花顺 MCP 请求失败：' + (e && e.message || e) };
  }
  const text = await r.text().catch(() => '');
  return { status: r.status, obj: parseMcpBody(text), text };
}

async function ensureCred() {
  const cred = loadCred();
  if (cred.error) return cred;
  if (!cred.accessToken || Date.now() > cred.expiresAt - 30000) {
    const rf = await refreshToken(cred);
    if (rf.error) return { error: rf.error };
  }
  return cred;
}

async function mcpCall(cred, method, params) {
  let res = await rawMcp(cred, { jsonrpc: '2.0', id: 1, method, params: params || {} });
  if (res.status === 401) {
    const rf = await refreshToken(cred);
    if (rf.error) return { error: rf.error };
    res = await rawMcp(cred, { jsonrpc: '2.0', id: 1, method, params: params || {} });
  }
  if (res.error) return { error: res.error };
  if (!res.obj || res.obj.error) {
    const m = res.obj && res.obj.error && (res.obj.error.message || res.obj.error);
    return { error: '同花顺 MCP 返回错误（HTTP ' + res.status + '）：' + (m || String(res.text || '').slice(0, 120)) };
  }
  return { result: res.obj.result };
}

async function toolCall(cred, name, args) {
  const r = await mcpCall(cred, 'tools/call', { name, arguments: args || {} });
  if (r.error) return r;
  const rs = r.result || {};
  const txt = (rs.content || []).filter(x => x && x.type === 'text').map(x => x.text).join('\n') || '';
  let data = null;
  try { data = JSON.parse(txt); } catch (e) { data = txt; }
  if (rs.isError) {
    const msg = typeof data === 'object' && data && (data.error || data.message) ? (data.error || data.message) : String(txt).slice(0, 200);
    return { error: '同花顺工具 ' + name + ' 返回错误：' + (msg || '未知') };
  }
  return { data };
}

function normAccounts(raw) {
  const g = raw && typeof raw === 'object' ? raw : {};
  const KEYS = [['fund_key', 'fundKey'], ['rzrq_fund_key', 'rzrqFundKey'], ['manual_id', 'manualId'],
    ['fund_id', 'fundId'], ['cust_id', 'custId']];
  const accounts = [];
  for (const [gk, param] of KEYS) {
    for (const a of (Array.isArray(g[gk]) ? g[gk] : [])) {
      const id = String((a && (a.id || a.fundKey || a.manualId || a.fundId || a.custId)) || '').trim();
      if (!id) continue;
      accounts.push({ id, name: String((a && a.name) || id), group: gk, param: String((a && a.param) || param),
        lastSyncTime: (a && a.lastSyncTime) || null });
    }
  }
  return { groups: g, accounts };
}

// 补齐工具要求的所有账户参数：未选中的一律传空字符串，不能省略
function acctArgs(acct) {
  const a = { fundKey: '', rzrqFundKey: '', manualId: '' };
  if (!acct) return a;
  if (acct.param === 'fundKey' || acct.param === 'rzrqFundKey' || acct.param === 'manualId') a[acct.param] = acct.id;
  return a;
}

function ymd(d) {
  return d.getUTCFullYear() + '-' + String(d.getUTCMonth() + 1).padStart(2, '0') + '-' + String(d.getUTCDate()).padStart(2, '0');
}
function dateChunks(from, to, days) {
  const out = [];
  const re = /^\d{4}-\d{2}-\d{2}$/;
  if (!re.test(from) || !re.test(to)) return out;
  let a = new Date(from + 'T00:00:00Z'), b = new Date(to + 'T00:00:00Z');
  if (!(a <= b)) return out;
  const maxChunks = 400;
  while (a <= b && out.length < maxChunks) {
    const e = new Date(Math.min(a.getTime() + (days - 1) * 86400000, b.getTime()));
    out.push([ymd(a), ymd(e)]);
    a = new Date(e.getTime() + 86400000);
  }
  return out;
}

async function fetchMoney(cred, accounts, from, to) {
  const rows = [], stats = [], chunks = dateChunks(from, to, CHUNK_DAYS);
  if (!chunks.length) return { error: '日期范围无效（需 yyyy-MM-dd 且 from ≤ to）' };
  for (const acct of accounts) {
    if (!['fundKey', 'rzrqFundKey', 'manualId'].includes(acct.param)) {
      stats.push({ id: acct.id, name: acct.name, count: 0, skipped: '资金流水接口不支持该账户分组（' + acct.group + '）' });
      continue;
    }
    const seen = new Set();
    let n = 0, err = '';
    outer:
    for (const [s, e] of chunks) {
      for (let page = 1; page <= MAX_PAGES; page++) {
        const args = Object.assign({ page: String(page), count: '200', startDate: s, endDate: e }, acctArgs(acct));
        const r = await toolCall(cred, 'queryMoneyHistory', args);
        if (r.error) { err = r.error; break outer; }
        const d = r.data || {};
        const list = Array.isArray(d.list) ? d.list : [];
        for (const x of list) {
          if (!x || typeof x !== 'object') continue;
          const k = [x.entryDate, x.stockCode, x.opName, x.entryCount, x.entryPrice, x.entryMoney, x.feeTotal, x.remark].join('|');
          if (seen.has(k)) continue;
          seen.add(k);
          rows.push(Object.assign({ _acc: acct.id, _accName: acct.name }, x));
          n++;
          if (rows.length >= 20000) break outer;
        }
        const mp = +d.maxPage || 1;
        if (!list.length || page >= mp) break;
      }
    }
    stats.push(err ? { id: acct.id, name: acct.name, count: n, error: err } : { id: acct.id, name: acct.name, count: n });
    if (rows.length >= 20000) break;
  }
  const failed = stats.length && stats.every(x => x.error || x.skipped);
  if (failed) return { error: stats[0].error || stats[0].skipped || '同花顺未返回流水', stats };
  return { rows, stats, chunks: chunks.length, chunkDays: CHUNK_DAYS };
}

async function main() {
  const op = String(process.argv[2] || '').trim();
  let inp = {};
  try { inp = JSON.parse(fs.readFileSync(0, 'utf8') || '{}'); } catch (e) { inp = {}; }
  let out;
  try {
    const cred = await ensureCred();
    if (cred.error) { out = { ok: false, error: cred.error }; }
    else if (op === 'accounts') {
      const r = await toolCall(cred, 'promptAccountSelection', { scope: 'all' });
      if (r.error) out = { ok: false, error: r.error };
      else { const na = normAccounts(r.data); out = { ok: true, groups: na.groups, accounts: na.accounts }; }
    } else if (op === 'money') {
      const accs = Array.isArray(inp.accounts) ? inp.accounts.filter(a => a && a.id) : [];
      if (!accs.length) out = { ok: false, error: '缺少账户列表' };
      else {
        const r = await fetchMoney(cred, accs, String(inp.from || ''), String(inp.to || ''));
        out = r.error ? { ok: false, error: r.error, stats: r.stats || [] } : Object.assign({ ok: true }, r);
      }
    } else if (op === 'token') {
      out = { ok: true, scope: cred.scope, expiresAt: cred.expiresAt };
    } else {
      out = { ok: false, error: '未知操作：' + op };
    }
  } catch (e) {
    out = { ok: false, error: 'TZZB 适配异常：' + String((e && e.message) || e).slice(0, 200) };
  }
  process.stdout.write(JSON.stringify(out));
}

if (require.main === module) main();
module.exports = { dateChunks, acctArgs, normAccounts };
