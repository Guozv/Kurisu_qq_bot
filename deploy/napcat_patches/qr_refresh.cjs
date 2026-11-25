"use strict";

module.exports = function makeQrRefresh(state, {timeoutMs = 10000, pollMs = 50} = {}) {
  let inFlight;
  const phases = new Set(["offline", "waiting_qrcode", "generating_qrcode"]);
  const canRefresh = () => phases.has(state.QQLoginPhase)
    && !(state.QQLoginStatus && state.OneBotContext?.core?.selfInfo?.online === true);
  return function refreshQRCode() {
    if (inFlight) return inFlight;
    if (!canRefresh()) return Promise.reject(new Error("当前登录阶段不能刷新二维码"));
    const previous = state.QQQRCodeURL;
    let timer;
    let closed = false;
    state.QQLoginPhase = "generating_qrcode";

    // The deadline includes requesting a QR code from the native login service.
    const deadline = new Promise((_, reject) => {
      timer = setTimeout(() => reject(new Error("二维码刷新超时：QQ 登录服务未返回新的二维码")), timeoutMs);
    });
    const request = Promise.resolve().then(async () => {
      if (closed || !canRefresh()) throw new Error("登录状态已变化，停止刷新二维码");
      await state.onRefreshQRCode();
      while (!closed && canRefresh()) {
        const url = state.QQQRCodeURL;
        if (url && url !== previous) {
          if (state.QQLoginPhase === "generating_qrcode") state.QQLoginPhase = "waiting_qrcode";
          return url;
        }
        await new Promise(resolve => setTimeout(resolve, pollMs));
      }
      throw new Error("登录状态已变化，停止刷新二维码");
    });
    inFlight = Promise.race([request, deadline]).finally(() => {
      closed = true;
      clearTimeout(timer);
      // A scan, successful authorization, or actual reconnect owns its own phase.
      if (state.QQLoginPhase === "generating_qrcode") {
        state.QQLoginPhase = state.QQQRCodeURL ? "waiting_qrcode" : "offline";
      }
      inFlight = undefined;
    });
    return inFlight;
  };
};
