"use strict";

const element = (id) => document.getElementById(id);
let csrfToken = "";
let authenticated = false;
let statusPending = false;
let lastStatus = null;
let qrRequestPending = false;
let recoverPending = false;
let qrExpiryTimer = null;
let nextNeroNetQr = 0;

const states = {
  online: "在线",
  reauth_required: "需要扫码",
  session_invalidated: "需要扫码",
  reconnecting: "重连中",
  transport_down: "消息连接中断",
  transport_stale: "消息连接异常",
  onebot_unreachable: "消息连接中断",
  core_unhealthy: "QQ 服务异常",
  wrong_account: "登录账号不匹配",
  suspect: "正在确认状态",
  recovering: "恢复中",
  maintenance: "维护中",
  unknown: "状态待确认",
};

const reasons = {
  session_invalidated: "QQ 登录已失效，请扫码恢复",
  quick_login_rejected: "快捷登录未成功，请扫码恢复",
  kicked_offline: "QQ 服务端通知账号离线",
  onebot_connection_failed: "机器人消息连接暂不可用",
  onebot_unreachable: "机器人消息连接暂不可用",
  transport_stale: "消息心跳已超时",
  heartbeat_stale: "机器人心跳已超时",
  qq_network_timeout: "QQ 实际网络请求无响应，收发可能异常",
  qq_network_unverified: "暂时无法验证 QQ 实际收发连接",
  qq_network_check_pending: "正在验证 QQ 实际收发连接",
  webui_unreachable: "正在确认 QQ 服务状态",
  webui_unauthorized: "管理服务连接需要检查",
  wrong_account: "请使用页面显示的机器人账号登录",
  account_mismatch: "请使用页面显示的机器人账号登录",
  online: "QQ 与机器人消息连接正常",
  ready: "QQ 与机器人消息连接正常",
  not_configured: "服务配置待完成",
};

function showMessage(id, message) {
  const target = element(id);
  target.textContent = message || "";
  target.hidden = !message;
}

function clearQr() {
  if (qrExpiryTimer) window.clearTimeout(qrExpiryTimer);
  qrExpiryTimer = null;
  element("qr-container").hidden = true;
  element("qr-image").removeAttribute("src");
  element("qr-placeholder").hidden = lastStatus?.protocol_backend === "neronet" && !lastStatus?.qr_available;
}

function showLogin() {
  const sportsDialog=element("sports-route-dialog");if(sportsDialog){sportsDialog.close();sportsDialog.replaceChildren();}
  authenticated = false;
  window.KurisuConsole?.clear();
  window.KurisuProfiles?.clear();
  nextNeroNetQr = 0;
  csrfToken = "";
  lastStatus = null;
  clearQr();
  element("sports-users").replaceChildren();
  element("sports-setup-link").value = "";
  element("sports-link-panel").hidden = true;
  element("dashboard").hidden = true;
  element("logout").hidden = true;
  element("shell-search").hidden = true;
  element("loading").hidden = true;
  element("login-view").hidden = false;
}

function showDashboard() {
  authenticated = true;
  element("login-view").hidden = true;
  element("loading").hidden = true;
  element("dashboard").hidden = false;
  element("logout").hidden = false;
  element("shell-search").hidden = false;
  element("password").value = "";
  element("remember").checked = false;
  showMessage("login-error", "");
  window.KurisuConsole?.activate();
}

let sessionRecovery=null;
async function readSession(){
  const data=await (await request("/api/session")).json();
  if(data.authenticated||!data.restore)return data;
  const restored=await (await request("/api/session/restore",{
    method:"POST",headers:{"X-CSRF-Token":data.restore}
  })).json();
  // Another tab may already have exchanged the same one-time device cookie.
  return restored.authenticated?restored:(await request("/api/session")).json();
}

async function recoverSession(previous){
  if(!authenticated)return false;
  if(previous!==csrfToken)return true;
  if(!sessionRecovery){
    sessionRecovery=readSession().then(data=>{
      if(!authenticated||!data.authenticated||!data.csrf_token)return false;
      if(previous===csrfToken)csrfToken=data.csrf_token;
      return true;
    }).finally(()=>{sessionRecovery=null;});
  }
  return sessionRecovery;
}

async function request(path, options = {}) {
  const { timeoutMs: customTimeout, restored=false, ...fetchOptions } = options;
  const initialToken=csrfToken;
  const headers = new Headers(fetchOptions.headers || {});
  if (fetchOptions.method && fetchOptions.method !== "GET" && path !== "/api/login" && path !== "/api/session/restore") {
    headers.set("X-CSRF-Token", csrfToken);
  }
  const controller = new AbortController();
  const timeoutMs = customTimeout || (path.includes("/background") ? 60000 : path === "/api/login-qr" ? 30000 : 20000);
  const timeout = window.setTimeout(() => controller.abort(), timeoutMs);
  try {
    const response = await fetch(path, {
      ...fetchOptions,
      headers,
      credentials: "same-origin",
      cache: "no-store",
      signal: controller.signal,
    });
    if (response.status === 401) {
      if(!restored && authenticated && initialToken && !["/api/login","/api/session","/api/session/restore"].includes(path)
          && await recoverSession(initialToken)){
        if(!fetchOptions.method||fetchOptions.method==="GET")return request(path,{...options,restored:true});
        throw new Error("已恢复登录。刚才的操作未自动重试，请核对状态后再操作。");
      }
      showLogin();
      throw new Error(
        path === "/api/login"
          ? "管理密码有误，请重新输入。"
          : "登录已过期，请重新登录。",
      );
    }
    if (!response.ok) {
      if (response.status === 429 && path !== "/api/recover-qq") throw Object.assign(new Error("操作较频繁，请稍后再试。"), {status:429});
      if (response.status === 403)
        throw new Error("操作验证已过期，请重新登录管理页。");
      if (path.startsWith("/api/login-qr") || path.startsWith("/api/sports/") || path.startsWith("/api/profiles/") || path.startsWith("/api/management/") || path.startsWith("/api/workspace/") || path === "/api/recover-qq") {
        const failure = await response.json().catch(() => ({}));
        const qrPath = path.startsWith("/api/login-qr") || path === "/api/recover-qq";
        const fallback = response.status === 413
          ? "上传内容过大（可能超出服务或反向代理限制）。"
          : qrPath
            ? "暂时无法获取二维码，请稍后刷新并查看连接状态。"
            : "请求处理失败（HTTP " + response.status + "），请稍后重试。";
        const message =
          typeof failure.detail === "string" && failure.detail.length <= 200
            ? failure.detail
            : fallback;
        throw Object.assign(new Error(message), {status: response.status});
      }
      throw new Error("管理服务暂时不可用，请稍后重试。");
    }
    return response;
  } catch (error) {
    if (error.name === "AbortError") throw new Error("连接超时，请稍后重试。");
    if (error instanceof TypeError)
      throw new Error("连接中断，请检查网络后重试。");
    throw error;
  } finally {
    window.clearTimeout(timeout);
  }
}

function dateTime(value, compact = false) {
  if (!value) return "—";
  const date = new Date(typeof value === "number" ? value * 1000 : value);
  if (!Number.isFinite(date.getTime())) return "—";
  return new Intl.DateTimeFormat("zh-CN", {
    timeZone: "Asia/Shanghai",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    ...(compact ? {} : { second: "2-digit" }),
    hour12: false,
  }).format(date);
}

function heartbeatText(seconds) {
  if (
    seconds === null ||
    seconds === undefined ||
    !Number.isFinite(Number(seconds))
  )
    return "等待心跳";
  if (seconds < 60) return `${Math.max(0, Math.floor(seconds))} 秒前`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)} 分钟前`;
  return `${Math.floor(seconds / 3600)} 小时前`;
}

function renderIncidents(incidents) {
  const list = element("incidents-list");
  list.replaceChildren();
  const records = Array.isArray(incidents) ? incidents.slice(0, 8) : [];
  element("incidents-empty").hidden = records.length > 0;
  for (const incident of records) {
    const recovered =
      incident.status === "recovered" || Boolean(incident.closed_at);
    const item = document.createElement("li");
    const dot = document.createElement("span");
    dot.className = recovered ? "event-dot recovered" : "event-dot";
    dot.setAttribute("aria-hidden", "true");
    const copy = document.createElement("div");
    const title = document.createElement("div");
    title.className = "event-title";
    title.textContent = recovered
      ? "连接已恢复"
      : states[incident.status] || "连接异常记录";
    const detail = document.createElement("div");
    detail.className = "event-detail";
    detail.textContent = recovered
      ? incident.reason === "session_invalidated"
        ? "QQ 登录失效后已重新连接"
        : "本次连接异常已恢复"
      : reasons[incident.reason] || "监管服务已记录本次状态变化";
    copy.append(title, detail);
    const time = document.createElement("span");
    time.className = "event-time";
    time.textContent = dateTime(incident.started_at, true);
    if (recovered)
      time.textContent += ` → ${dateTime(incident.closed_at, true)}`;
    item.append(dot, copy, time);
    list.append(item);
  }
}

function renderStatus(data) {
  lastStatus = data;
  const neronet = data.protocol_backend === "neronet";
  for (const control of document.querySelectorAll("[data-native-login]")) {
    if (control.id !== "qr-placeholder" || element("qr-container").hidden || neronet)
      control.hidden = neronet;
  }
  element("neronet-login-note").hidden = !neronet || data.ready || data.qr_available;
  if (neronet) {
    element("refresh-qr").hidden = !data.qr_available;
    element("qr-placeholder").hidden = !data.qr_available || !element("qr-container").hidden;
  }
  element("qr-title").textContent = neronet ? "NeroNet 连接" : "QQ 登录与重连";
  const supervisor = data.supervisor || {};
  const status = data.ready
    ? "online"
    : data.status || supervisor.status || "unknown";
  const needsLogin = neronet ? data.qr_available === true : (
    status === "reauth_required" || status === "session_invalidated" || data.login_phase === "waiting_qrcode"
  );
  const generatingQr = !neronet && data.login_phase === "generating_qrcode";
  const networkUnresponsive = !data.ready && data.reason === "qq_network_timeout";
  const online = data.ready === true;
  const qqLoggedIn = online || status === "online";
  const canRequestQr = data.qr_available !== false && !qqLoggedIn;
  const warning = [
    "reconnecting",
    "suspect",
    "recovering",
    "maintenance",
  ].includes(status);
  element("connection-status").textContent = states[status] || "状态待确认";
  window.KurisuShell?.status(data);
  element("status-indicator").className =
    `status-indicator ${online ? "online" : warning ? "warning" : "offline"}`;
  element("bot-account").textContent = data.bot_qq ? String(data.bot_qq) : "—";
  element("business-ready").textContent = online
    ? "可收发消息"
    : "等待连接恢复";
  element("heartbeat").textContent = heartbeatText(data.heartbeat_age_seconds);
  element("updated-at").textContent =
    `更新于 ${dateTime(data.updated_at || Date.now() / 1000)}`;
  element("supervisor-status").textContent =
    states[supervisor.status] || "状态待确认";
  element("supervisor-reason").textContent =
    reasons[supervisor.reason] ||
    (online ? "QQ 与机器人消息连接正常" : "正在检查连接，请稍候");
  element("last-recovered").textContent = dateTime(
    supervisor.last_recovered_at,
  );
  const badge = element("login-badge");
  badge.textContent = qqLoggedIn
    ? "已连接"
    : networkUnresponsive
      ? "QQ 收发异常"
      : generatingQr
      ? "正在生成二维码"
      : needsLogin
      ? "需要手机确认"
      : states[status] || "检查连接中";
  badge.className = `badge ${qqLoggedIn ? "online" : warning ? "warning" : ""}`;
  element("login-description").textContent = neronet
    ? (online ? "NeroNet 已连接，聊天与后台通知可继续收发。" : needsLogin ? `请用机器人 QQ ${data.bot_qq || ""} 扫描下方二维码，并在手机确认登录。` : "尚未确认 NeroNet 可以收发消息，请检查 QQ 登录和 OneBot 连接。")
    : online
    ? "QQ 已登录，聊天与后台通知可继续收发。"
    : qqLoggedIn
      ? "QQ 已登录，正在等待机器人消息连接恢复。"
      : networkUnresponsive
        ? "QQ 登录标记仍在，但实际网络请求无响应。需要恢复连接端，此时取码接口可能仍报告已登录。"
        : generatingQr
        ? "QQ 登录端正在生成二维码。若长时间没有变化，登录端可能卡住，重复点击不会加快生成。"
        : needsLogin
        ? `请用机器人 QQ ${data.bot_qq || ""} 扫描下方二维码，并在手机确认登录。`
        : !canRequestQr
        ? "已暂停取码，请等待页面更新连接状态。"
        : "请留意连接状态。需要重新授权时，可在此获取登录二维码。";
  element("qr-placeholder-text").textContent = qqLoggedIn
    ? "QQ 已登录"
    : canRequestQr ? "需要登录时，点击下方按钮获取二维码" : "当前状态无法获取二维码";
  const recovery = data.manual_recovery || {};
  const recovering = recoverPending || recovery.status === 'running';
  element('recover-qq').disabled = neronet || recovering || data.recovery_available !== true;
  element('recover-qq').textContent = recovering ? '正在恢复 QQ 连接端…' : '恢复 QQ 连接端（可能需要重新扫码）';
  if(neronet) showMessage('recover-message', '');
  else if(recovery.status) showMessage('recover-message', recovery.status === 'running' ? '正在重启连接端，请勿重复操作。' :
    recovery.status === 'completed' ? '上次恢复操作完成于 '+dateTime(recovery.finished_at)+'。当前是否可用请查看连接状态；需要登录时请获取二维码。' :
    '上次恢复未确认成功，请核对当前连接状态。恢复不会自动重复执行。');
  element("refresh-qr").disabled = !canRequestQr || qrRequestPending || recovering;
  element("refresh-qr").textContent = qqLoggedIn
    ? "QQ 已登录"
    : qrRequestPending
      ? "正在获取二维码…"
      : "获取 / 刷新登录二维码";
  if (qqLoggedIn || (neronet && !canRequestQr)) {
    nextNeroNetQr = 0;
    clearQr();
    showMessage("qr-message", "");
  }
  const features = data.features || {};
  for (const name of ["vision", "websearch", "speech"]) {
    const target = element(`feature-${name}`);
    target.textContent = features[name]
      ? "已启用"
      : name === "speech"
        ? "稍后启用"
        : "已关闭";
    target.className = `feature-state ${features[name] ? "enabled" : ""}`;
  }
  renderIncidents(data.incidents);
}

async function refreshStatus() {
  if (!authenticated || statusPending || document.hidden) return;
  statusPending = true;
  try {
    const response = await request("/api/status");
    const data = await response.json();
    if (!authenticated) return;
    renderStatus(data);
    showMessage("dashboard-error", "");
    if (data.protocol_backend === "neronet" && data.qr_available && element("qr-container").hidden &&
        Date.now() >= nextNeroNetQr) void loadQr(false);
  } catch (error) {
    window.KurisuShell?.status(null);
    if (lastStatus?.protocol_backend === "neronet") {
      lastStatus = {...lastStatus, qr_available: false};
      clearQr();
      element("refresh-qr").hidden = true;
    }
    if (authenticated)
      showMessage(
        "dashboard-error",
        `${error.message} 上方状态为最近一次获取的结果。`,
      );
  } finally {
    statusPending = false;
  }
}

element("login-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = element("login-button");
  button.disabled = true;
  button.textContent = "正在验证…";
  showMessage("login-error", "");
  try {
    const response = await request("/api/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ password: element("password").value, remember: element("remember").checked }),
    });
    const data = await response.json();
    csrfToken = data.csrf_token || "";
    showDashboard();
    await refreshStatus();
  } catch (error) {
    showMessage("login-error", error.message);
  } finally {
    button.disabled = false;
    button.textContent = "进入管理页 →";
  }
});

element("logout").addEventListener("click", async () => {
  element("logout").disabled = true;
  try {
    await request("/api/logout", { method: "POST" });
    showLogin();
  } catch (error) {
    if (authenticated) showMessage("dashboard-error", error.message);
  } finally {
    element("logout").disabled = false;
  }
});

async function loadQr(manual) {
  if (qrRequestPending || !authenticated || lastStatus?.ready || lastStatus?.qr_available === false ||
      recoverPending || (!manual && document.hidden)) return;
  const neronet = lastStatus?.protocol_backend === "neronet";
  const session = csrfToken;
  if (neronet) nextNeroNetQr = Date.now() + 15000;
  qrRequestPending = true;
  element("refresh-qr").disabled = true;
  element("refresh-qr").textContent = "正在获取二维码…";
  showMessage("qr-message", "");
  clearQr();
  try {
    let imageResponse;
    let data = {};
    if (neronet && !manual) {
      try {
        imageResponse = await request("/api/login-qr.png");
      } catch (error) {
        if (error.status !== 404 || !authenticated || csrfToken !== session ||
            !lastStatus?.qr_available || document.hidden) throw error;
        imageResponse = await request("/api/login-qr", { method: "POST" });
      }
    } else {
      const response = await request("/api/login-qr", { method: "POST" });
      if (neronet) imageResponse = response;
      else {
        data = await response.json();
        imageResponse = await request("/api/login-qr.png");
      }
    }
    const blob = await imageResponse.blob();
    const imageData = await new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(reader.result);
      reader.onerror = () =>
        reject(new Error("二维码图片读取失败，请重新获取。"));
      reader.readAsDataURL(blob);
    });
    if (!authenticated || csrfToken !== session || lastStatus?.ready || lastStatus?.status === "online" ||
        (neronet && !lastStatus?.qr_available))
      return;
    element("qr-image").src = imageData;
    element("qr-placeholder").hidden = true;
    element("qr-container").hidden = false;
    element("qr-created").textContent =
      neronet ? "QQ 当前登录二维码 · 请及时扫码"
        : `生成于 ${dateTime(data.generated_at || Date.now() / 1000)} · 请及时扫码`;
    showMessage(
      "qr-message",
      "请用机器人账号扫码，并在手机确认。登录成功后页面会自动更新。",
    );
    qrExpiryTimer = window.setTimeout(() => {
      clearQr();
      if (neronet) {
        showMessage("qr-message", "正在核对二维码状态…");
        void refreshStatus();
      } else showMessage("qr-message", "二维码已过期，请点击上方按钮重新获取。");
    }, neronet ? 25000 : Math.max(0, (data.expires_at - Date.now() / 1000) * 1000));
  } catch (error) {
    if (authenticated && csrfToken === session && (!neronet || lastStatus?.qr_available))
      showMessage("qr-message", error.message);
  } finally {
    qrRequestPending = false;
    const qqLoggedIn = lastStatus?.ready || lastStatus?.status === "online";
    element("refresh-qr").disabled = Boolean(qqLoggedIn || lastStatus?.qr_available === false || recoverPending);
    element("refresh-qr").textContent = qqLoggedIn
      ? "QQ 已登录"
      : "获取 / 刷新登录二维码";
    if (manual) await refreshStatus();
  }
}
element("refresh-qr").addEventListener("click", () => loadQr(true));

async function initialize() {
  try {
    const data=await readSession();
    if (!data.authenticated) {
      showLogin();
      return;
    }
    csrfToken = data.csrf_token || "";
    showDashboard();
    await refreshStatus();
  } catch (error) {
    showLogin();
    showMessage("login-error", error.message);
  }
}

let nextStatusPoll = 0;
window.setInterval(() => {
  if (!authenticated || document.hidden || Date.now() < nextStatusPoll) return;
  nextStatusPoll = Date.now() + (lastStatus?.protocol_backend === "neronet" && lastStatus.qr_available ? 5000 : 15000);
  void refreshStatus();
}, 5000);
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) refreshStatus();
});
initialize();

let sportsEnabled = false;
async function sportsPost(path, data) {
  const response = await request('/api/sports/' + path, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(data)});
  return response.json();
}
function sportsMessage(text) { element('sports-admin-message').textContent = text; showMessage('sports-admin-error',''); }
function showSportsLink(result) {
  element('sports-setup-link').value = result.url;
  element('sports-link-panel').hidden = false;
  sportsMessage('QQ '+result.qq+' 的设置链接已生成，24小时单次有效。请仅发给本人。');
}
async function loadSportsAccounts() {
  if(!authenticated) return;
  try {
    const response = await request('/api/sports/users'); const data = await response.json();
    if(!authenticated) return;
    sportsEnabled = data.enabled;
    element('sports-feature').textContent = data.maintenance ? '校园跑正在更新' : sportsEnabled ? '关闭校园跑总开关' : '开启校园跑总开关';
    element('sports-feature').disabled=Boolean(data.maintenance);
    element('sports-invite-form').querySelector('button').disabled=Boolean(data.maintenance);
    element('sports-users').replaceChildren();
    for(const user of data.users) {
      const row=document.createElement('div'); row.className='sports-account-row';
      const title=document.createElement('strong'); title.textContent='QQ '+user.qq+(user.label?' · '+user.label:'')+(user.is_owner?'（本人）':'');row.append(title);
      const state=document.createElement('p');state.className='muted';state.textContent=!user.active?'已撤销授权':user.has_password?'已设置网页密码':'等待设置网页密码';row.append(state);
      const actions=document.createElement('div');actions.className='sports-account-actions';
      const add=(text,action)=>{const b=document.createElement('button');b.type='button';b.className='button button-quiet';b.textContent=text;b.disabled=Boolean(data.maintenance);b.onclick=async()=>{b.disabled=true;try{await action();await loadSportsAccounts();}catch(error){if(authenticated)showMessage('sports-admin-error',error.message);}finally{b.disabled=false;}};actions.append(b);};
      if(user.active) {
        const routeButton=document.createElement('button');routeButton.type='button';routeButton.className='button button-quiet';routeButton.textContent='路线与历史轨迹';
        routeButton.onclick=()=>showSportsRoutes(user.qq);actions.append(routeButton);
      }
      if(!user.has_password) add(user.active?'生成首次设置链接':'重新邀请',async()=>showSportsLink(await sportsPost('users/setup',{qq:user.qq,label:user.label})));
      if(user.active&&user.has_password) add('重置网页密码',async()=>{
        if(!window.confirm('重置 QQ '+user.qq+' 的网页密码？旧网页会话立即失效，但校园登录和定时设置保持不变。'))return;
        showSportsLink(await sportsPost('users/reset',{qq:user.qq}));
      });
      if(user.active&&!user.is_owner) add('撤销校园跑授权',async()=>{
        if(!window.confirm('撤销 QQ '+user.qq+' 的校园跑授权？定时将关闭，未提交任务会取消，校园凭据将清理。已提交记录不能撤回。'))return;
        await sportsPost('users/revoke',{qq:user.qq});sportsMessage('已撤销该用户授权。');
      });
      row.append(actions);element('sports-users').append(row);
    }
  } catch(error) { if(authenticated) showMessage('sports-admin-error',error.message); }
}
element('sports-invite-form').onsubmit=async event=>{
  event.preventDefault();const b=event.target.querySelector('button');b.disabled=true;
  try {showSportsLink(await sportsPost('users/setup',{qq:element('sports-qq').value.trim(),label:element('sports-label').value.trim()}));await loadSportsAccounts();}
  catch(error){if(authenticated)showMessage('sports-admin-error',error.message);}finally{b.disabled=false;}
};
element('sports-users-refresh').onclick=loadSportsAccounts;
element('sports-copy-link').onclick=async()=>{
  try{await navigator.clipboard.writeText(element('sports-setup-link').value);sportsMessage('链接已复制，请仅发给对应本人。');}
  catch{element('sports-setup-link').select();sportsMessage('请手动复制选中的链接。');}
};
element('sports-feature').onclick=async()=>{
  if(sportsEnabled&&!window.confirm('关闭校园跑总开关后将停止执行并取消排队任务，已提交记录不能撤回。确定关闭？'))return;
  const b=element('sports-feature');b.disabled=true;
  try{await sportsPost('feature',{enabled:!sportsEnabled});await loadSportsAccounts();sportsMessage('校园跑总开关已更新。');}
  catch(error){if(authenticated)showMessage('sports-admin-error',error.message);}finally{b.disabled=false;}
};

// Explicit administrator action; never follows a polling failure automatically.
element('recover-qq').addEventListener('click', async () => {
  if(recoverPending || !authenticated || lastStatus?.protocol_backend === "neronet" || lastStatus?.recovery_available !== true) return;
  recoverPending=true; element('recover-qq').disabled=true; clearQr();
  showMessage('recover-message','正在提交恢复请求…');
  try {
    const response=await request('/api/recover-qq',{method:'POST'}); await response.json();
    showMessage('recover-message','恢复已开始，请等待连接状态更新；需要时再获取二维码。');
  } catch(error) { if(authenticated) showMessage('recover-message',error.message); }
  finally { recoverPending=false; await refreshStatus(); }
});

let sportsRouteEpoch=0;
async function showSportsRoutes(qq,page=1) {
  let dialog=element('sports-route-dialog');
  if(!dialog){dialog=document.createElement('dialog');dialog.id='sports-route-dialog';document.body.append(dialog);}
  const epoch=++sportsRouteEpoch;dialog.replaceChildren();
  const close=document.createElement('button');close.textContent='关闭路线图';close.onclick=()=>{sportsRouteEpoch++;dialog.close();dialog.replaceChildren();};dialog.append(close);
  const message=document.createElement('p');message.textContent='正在读取路线…';dialog.append(message);
  const picture=document.createElement('img');picture.alt='校园跑路线地图';picture.hidden=true;dialog.append(picture);
  const list=document.createElement('div');list.className='sports-route-list';dialog.append(list);
  if(!dialog.open)dialog.showModal();
  let imageEpoch=0;
  const loadImage=async(path,title)=>{
    const imageId=++imageEpoch;picture.hidden=true;message.textContent='正在读取 '+title+'…';
    try {
      const response=await request(path);const blob=await response.blob();
      if(!blob.type.startsWith('image/'))throw Error('路线图片格式异常');
      const src=await new Promise((resolve,reject)=>{const r=new FileReader();r.onload=()=>resolve(r.result);r.onerror=reject;r.readAsDataURL(blob);});
      if(!authenticated||epoch!==sportsRouteEpoch||imageId!==imageEpoch||!dialog.open)return;
      picture.src=src;picture.hidden=false;message.textContent=title+'；历史图使用原始留存坐标，不代表学校已审核有效。';
    }catch(e){if(epoch===sportsRouteEpoch&&imageId===imageEpoch)message.textContent=e.message;}
  };
  const button=(title,action)=>{const b=document.createElement('button');b.textContent=title;b.onclick=action;list.append(b);};
  button('当前配置路线',()=>loadImage('/api/sports/users/'+qq+'/route/image','当前配置路线（非已完成运动）'));
  try{
    const response=await request('/api/sports/users/'+qq+'/routes?page='+page);const data=await response.json();
    if(!authenticated||epoch!==sportsRouteEpoch||!dialog.open)return;
    for(const job of data.jobs)button('#'+job.id+' · '+job.day+' · 查看轨迹',()=>loadImage('/api/sports/users/'+qq+'/jobs/'+job.id+'/route/image','任务 #'+job.id));
    if(data.page>1)button('上一页',()=>showSportsRoutes(qq,data.page-1));
    if(data.page<data.pages)button('下一页',()=>showSportsRoutes(qq,data.page+1));
    await loadImage('/api/sports/users/'+qq+'/route/image','当前配置路线（非已完成运动）');
  }catch(e){if(epoch===sportsRouteEpoch)message.textContent=e.message;}
}
