#!/usr/bin/env node
/**
 * run_jest_lite.js — 零依赖的 Jest 子集 runner，用于在没有 node_modules 的环境里
 * 跑 tests/chan.test.js（格式与 Jest 一致，装了 Jest 之后可直接 `npx jest tests/chan.test.js`）。
 *
 * 用法：node tools/run_jest_lite.js tests/chan.test.js
 */
const path = require('path');

const file = process.argv[2];
if (!file) {
  console.error('用法: node tools/run_jest_lite.js <test-file.js>');
  process.exit(2);
}

let pass = 0, fail = 0;
const failures = [];
const stack = [];
let current = null;

function label(name) {
  return stack.concat(name).filter(Boolean).join(' › ');
}

function fmt(v) {
  if (typeof v === 'string') return JSON.stringify(v);
  try { return JSON.stringify(v); } catch { return String(v); }
}

function deepEqual(a, b) {
  if (a === b) return true;
  if (typeof a !== typeof b || a === null || b === null || typeof a !== 'object') {
    return Number.isNaN(a) && Number.isNaN(b);
  }
  if (Array.isArray(a) !== Array.isArray(b)) return false;
  const ka = Object.keys(a), kb = Object.keys(b);
  if (ka.length !== kb.length) return false;
  return ka.every(k => deepEqual(a[k], b[k]));
}

function makeMatchers(actual, negate) {
  const check = (ok, msg) => {
    if (negate ? ok : !ok) throw new Error(msg);
  };
  const m = {
    toBe: exp => check(Object.is(actual, exp) || actual === exp,
      '期望 ' + fmt(actual) + (negate ? ' 不' : ' ') + '严格等于 ' + fmt(exp)),
    toEqual: exp => check(deepEqual(actual, exp),
      '期望 ' + fmt(actual) + (negate ? ' 不' : ' ') + '深等于 ' + fmt(exp)),
    toBeGreaterThan: exp => check(actual > exp, '期望 ' + fmt(actual) + (negate ? ' 不' : ' ') + '大于 ' + fmt(exp)),
    toBeGreaterThanOrEqual: exp => check(actual >= exp, '期望 ' + fmt(actual) + (negate ? ' 不' : ' ') + '≥ ' + fmt(exp)),
    toBeLessThan: exp => check(actual < exp, '期望 ' + fmt(actual) + (negate ? ' 不' : ' ') + '小于 ' + fmt(exp)),
    toBeLessThanOrEqual: exp => check(actual <= exp, '期望 ' + fmt(actual) + (negate ? ' 不' : ' ') + '≤ ' + fmt(exp)),
    toBeTruthy: () => check(!!actual, '期望 ' + fmt(actual) + (negate ? ' 不' : ' ') + '为真'),
    toBeFalsy: () => check(!actual, '期望 ' + fmt(actual) + (negate ? ' 不' : ' ') + '为假'),
    toBeNull: () => check(actual === null, '期望 ' + fmt(actual) + (negate ? ' 不' : ' ') + '为 null'),
    toBeDefined: () => check(actual !== undefined, '期望值已定义，实际 undefined'),
    toContain: exp => check(Array.isArray(actual) ? actual.some(x => deepEqual(x, exp)) : String(actual).includes(exp),
      '期望 ' + fmt(actual) + (negate ? ' 不' : ' ') + '包含 ' + fmt(exp)),
    toHaveLength: exp => check(actual != null && actual.length === exp,
      '期望长度 ' + exp + '，实际 ' + (actual && actual.length)),
    toThrow: exp => {
      let threw = false, err = null;
      try { actual(); } catch (e) { threw = true; err = e; }
      if (exp === undefined) return check(threw, '期望抛出异常，但没有抛');
      return check(threw && String(err && err.message || err).includes(exp),
        '期望抛出包含 "' + exp + '" 的异常，实际 ' + (threw ? fmt(String(err && err.message)) : '未抛出'));
    },
  };
  return m;
}

function expect(actual) {
  const m = makeMatchers(actual, false);
  m.not = makeMatchers(actual, true);
  return m;
}

function runTest(name, fn) {
  const full = label(name);
  const t0 = Date.now();
  try {
    fn();
    pass++;
    console.log('  ✓ ' + full + '  (' + (Date.now() - t0) + 'ms)');
  } catch (e) {
    fail++;
    failures.push({ full, message: e && e.message || String(e), stack: e && e.stack });
    console.log('  ✗ ' + full);
    console.log('    ' + String(e && e.message || e).split('\n').join('\n    '));
  }
}

global.describe = (name, fn) => { stack.push(name); try { fn(); } finally { stack.pop(); } };
global.it = global.test = (name, fn) => runTest(name, fn);
global.beforeEach = () => {};
global.afterEach = () => {};
global.expect = expect;

console.log('\n运行 ' + path.basename(file) + '\n');

try {
  require(path.resolve(file));
} catch (e) {
  console.error('\n加载测试文件失败：');
  console.error(e && e.stack || e);
  process.exit(2);
}

console.log('\n────────────────────────────────────────');
console.log('通过 ' + pass + ' · 失败 ' + fail + ' · 共 ' + (pass + fail));
if (fail) {
  console.log('\n失败清单：');
  failures.forEach((f, i) => console.log('  ' + (i + 1) + ') ' + f.full + '\n     ' + f.message));
  process.exit(1);
}
