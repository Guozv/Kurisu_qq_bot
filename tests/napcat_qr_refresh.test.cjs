'use strict';

const assert = require('node:assert/strict');
const {test} = require('node:test');
const makeRefresh = require('../deploy/napcat_patches/qr_refresh.cjs');

function fixture(options) {
  const state = {QQLoginPhase: 'waiting_qrcode', QQQRCodeURL: 'old', QQLoginError: 'prior login error'};
  return {state, refresh: makeRefresh(state, options ?? {timeoutMs: 40, pollMs: 2})};
}

test('native rejection releases the phase and allows a manual retry', async () => {
  const {state, refresh} = fixture();
  state.onRefreshQRCode = () => { throw new Error('native request rejected'); };
  await assert.rejects(refresh(), /native request rejected/);
  assert.equal(state.QQLoginPhase, 'waiting_qrcode');
  assert.equal(state.QQLoginError, 'prior login error');
  state.onRefreshQRCode = () => { state.QQQRCodeURL = 'fresh'; };
  assert.equal(await refresh(), 'fresh');
});

test('the same deadline covers a native callback that never settles', async () => {
  const {state, refresh} = fixture();
  state.QQQRCodeURL = '';
  state.onRefreshQRCode = () => new Promise(() => {});
  await assert.rejects(refresh(), /刷新超时/);
  assert.equal(state.QQLoginPhase, 'offline');
});

test('unchanged or absent QR callbacks never return the old URL as fresh', async () => {
  const {state, refresh} = fixture();
  state.onRefreshQRCode = () => {};
  await assert.rejects(refresh(), /刷新超时/);
  assert.equal(state.QQQRCodeURL, 'old');
  assert.equal(state.QQLoginPhase, 'waiting_qrcode');
});

test('simultaneous refresh requests perform one native request', async () => {
  const {state, refresh} = fixture({timeoutMs: 1000, pollMs: 2});
  let finish;
  let calls = 0;
  state.onRefreshQRCode = () => {
    calls++;
    return new Promise(resolve => { finish = resolve; });
  };
  const a = refresh();
  const b = refresh();
  assert.equal(a, b);
  await Promise.resolve();
  state.QQQRCodeURL = 'fresh';
  state.QQLoginPhase = 'waiting_qrcode';
  finish();
  assert.deepEqual(await Promise.all([a, b]), ['fresh', 'fresh']);
  assert.equal(calls, 1);
});

for (const phase of ['qrcode_scanned', 'initializing', 'ready', 'reconnecting']) {
  test(`a native transition to ${phase} keeps its phase and stops the refresh`, async () => {
    const {state, refresh} = fixture();
    state.onRefreshQRCode = () => {
      state.QQLoginPhase = phase;
      state.QQQRCodeURL = 'changed';
    };
    await assert.rejects(refresh(), /登录状态已变化/);
    assert.equal(state.QQLoginPhase, phase);
  });
}

test('a confirmed login cannot request a fresh QR even if a waiting phase is stale', async () => {
  const {state, refresh} = fixture();
  state.QQLoginStatus = true;
  state.OneBotContext = {core: {selfInfo: {online: true}}};
  state.onRefreshQRCode = () => { assert.fail('online account called native refresh'); };
  await assert.rejects(refresh(), /不能刷新/);
});

test('a late callback from a timed-out attempt cannot undo a successful retry', async () => {
  const {state, refresh} = fixture();
  let finish;
  state.onRefreshQRCode = () => new Promise(resolve => { finish = resolve; });
  await assert.rejects(refresh(), /刷新超时/);
  state.onRefreshQRCode = () => { state.QQQRCodeURL = 'fresh'; };
  assert.equal(await refresh(), 'fresh');
  finish();
  await Promise.resolve();
  assert.equal(state.QQLoginPhase, 'waiting_qrcode');
});
