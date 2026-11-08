'use strict';
let csrf = '', loginId = '', timer;
const $ = id => document.getElementById(id);
const say = text => { $('status').textContent = text; };
const field = (form, name) => $(form).elements.namedItem(name);
const states = {accepted:'提交成功，待审核', invalid:'记录无效', uncertain:'结果待确认，请在校园跑应用检查', sensor_failed:'主记录成功，传感器补传失败', failed:'未提交', queued:'排队中', running:'处理中', cancelled:'已取消'};
async function api(path, data) {
  const r = await fetch('/sports/api/' + path, {method:data ? 'POST' : 'GET', headers:{'Content-Type':'application/json', 'X-CSRF-Token':csrf}, body:data ? JSON.stringify(data) : undefined});
  const value = await r.json();
  if (!r.ok) throw Error(typeof value.detail === 'string' ? value.detail : '操作失败，请重试。');
  return value;
}
function render(me, fill) {
  csrf = me.csrf;
  const p = me.profile;
  if (fill) for (const k of ['name','route','distance']) field('profile', k).value = p[k];
  $('panel').hidden = false;
  const loggedIn = p.token_exp > Date.now() / 1000;
  $('check').disabled = !loggedIn;
  $('records-refresh').disabled = !loggedIn;
  $('check').textContent = loggedIn ? '只读自检' : '登录成功后可自检';
  const timing=me.schedule ? (me.schedule.enabled ? `${me.schedule.mode==='random'?'随机区间 ':''}${me.schedule.clock}` : '关闭') : (p.auto?p.clock:'关闭');
  $('summary').textContent = `QQ ${me.qq} · ${p.masked || '未登录'} · 登录态${loggedIn ? '有效' : '未建立或已过期'} · 定时${timing}`;
  if(me.schedule && me.schedule.enabled && me.schedule.mode==='random') {
    const plan=me.schedule;
    const at=plan.planned_at ? new Date(plan.planned_at*1000).toLocaleTimeString('zh-CN',{timeZone:'Asia/Shanghai',hour:'2-digit',minute:'2-digit',hour12:false}) : '';
    const state=at?`今日计划 ${at}${({queued:'（已入队）',running:'（执行中）',handled:'（已处理）'}[plan.today_state]||'')}`:({handled:'今日已处理，当前设置明日起执行',tomorrow:'今日无剩余完整分钟，明日起执行',waiting_plan:'今日计划待生成',queued:'今日任务已入队',running:'今日任务执行中'}[plan.today_state]||'');
    $('summary').textContent+=`（北京时间） · ${state}`;
  }
  $('jobs').textContent = me.jobs.map(j => `#${j.id} ${states[j.state] || j.state}`).join('\n') || '暂无任务';
}
async function refresh(fill = true) { const me = await api('me'); render(me, fill); return me; }
async function saveProfile() {
  const name = field('profile', 'name').value.trim();
  const route = field('profile', 'route').value;
  const distance = Number(field('profile', 'distance').value);
  if (!name || name.length > 40) throw Error('请先填写姓名（1–40字）。');
  if (!Number.isInteger(distance) || distance < 2000 || distance > 10000) throw Error('距离单位是米，请填写 2000–10000 的整数，例如 2050；不要填写 2.05。');
  await api('profile', {name, route, distance});
  await refresh(false);
}
$('profile').onsubmit = async e => {
  e.preventDefault();
  const button = e.target.querySelector('button'); button.disabled = true;
  try { say('正在保存个人参数…'); await saveProfile(); say('个人参数已保存。下一步：填写学号和校园密码，点击“开始登录”。'); }
  catch (error) { say(error.message); }
  finally { button.disabled = false; }
};
async function poll() {
  try {
    const r = await api('login/state', {id:loginId});
    say(r.message || ({running:'登录处理中，请稍候…', captcha:'请输入下方图片验证码并提交。', dynamic:'请输入企业微信收到的动态验证码并提交。'}[r.status] || r.status));
    $('challenge').hidden = !['captcha','dynamic'].includes(r.status);
    $('prompt').textContent = r.status === 'dynamic' ? '企业微信动态验证码' : '图片验证码';
    $('captcha').hidden = !r.image;
    if (r.image) $('captcha').src = 'data:image/png;base64,' + r.image;
    if (['ok','error'].includes(r.status)) {
      clearInterval(timer); $('login').querySelector('button').disabled = false;
      if (r.status === 'ok') { await refresh(false); say('校园账号登录成功。下一步：点击“只读自检”。'); }
    }
  } catch (error) { clearInterval(timer); say(error.message); $('login').querySelector('button').disabled = false; }
}
$('login').onsubmit = async e => {
  e.preventDefault();
  const button = e.target.querySelector('button');
  const username = field('login','username').value.trim();
  const password = field('login','password').value;
  if (!username || username.length > 64 || /[\s\u0000-\u001f\u007f]/.test(username)) { say('请填写完整学号或工号，保留 U 等字母前缀；账号中不要包含空格。'); return; }
  if (!password || password.length > 256) { say('请填写校园密码。密码仅用于本次登录。'); return; }
  button.disabled = true;
  try {
    say('正在保存参数并开始校园登录…'); await saveProfile();
    const data = {username, password};
    field('login','password').value = '';
    let r;
    try { r = await api('login', data); } finally { data.password = ''; }
    loginId = r.id; clearInterval(timer); timer = setInterval(poll, 2000); await poll();
  } catch (error) { say(error.message); button.disabled = false; }
};
$('challenge').onsubmit = async e => {
  e.preventDefault();
  const answer = field('challenge','answer').value.trim();
  if (!answer) { say('请填写验证码。'); return; }
  try { await api('login/state', {id:loginId, answer}); field('challenge','answer').value = ''; $('challenge').hidden = true; say('验证码已提交，正在验证…'); }
  catch (error) { say(error.message); }
};
$('check').onclick = async () => {
  $('check').disabled = true;
  try { say('正在进行只读自检…'); const r = await api('check', {}); say(r.message + (r.in_sport_time === false ? ' 当前不在允许运动时段。' : '')); await refresh(false); }
  catch (error) { say(error.message); $('check').disabled = false; }
};
(async () => {
  try {
    const token = new URLSearchParams(location.hash.slice(1)).get('token');
    history.replaceState(null, '', location.pathname);
    if (token) await api('exchange', {token});
    const me = await refresh();
    say(me.profile.token_exp > Date.now()/1000 ? '校园登录态有效，可以进行只读自检。' : '请填写个人参数、学号和校园密码，再点击“开始登录”。');
  } catch (error) { say(error.message); }
})();

let recordsPage = 1, recordsPages = 1, recordsBusy = false;
function recordNode(tag, content) { const node=document.createElement(tag); node.textContent=content; return node; }
async function loadRecords(page=1, refreshData=false) {
  if (recordsBusy) return;
  recordsBusy=true;
  for (const id of ['records-refresh','records-prev','records-next']) $(id).disabled=true;
  $('records-info').textContent='正在向学校查询本学期记录…';
  if (page===1 && refreshData) { $('records-list').replaceChildren(); $('records-summary').replaceChildren(); $('records-page').textContent=''; }
  try {
    const result=await api('records', {page, refresh:refreshData});
    recordsPage=result.page; recordsPages=result.pages;
    const when=new Date(result.checked_at*1000).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai'});
    $('records-info').textContent=`本学期：${result.term.name}（${result.term.start.slice(0,10)} 至 ${result.term.end.slice(0,10)}）；共 ${result.total} 条记录；查询时间：${when}（北京时间）${result.cached?'，使用最近缓存':''}。` + (result.notices||[]).join(' ');
    $('records-page').textContent=`第 ${result.page}/${result.pages} 页`;
    $('records-summary').replaceChildren();
    if (result.summary) {
      $('records-summary').append(recordNode('strong',result.summary.tips||'学校当前学期汇总'));
      for (const metric of result.summary.metrics) $('records-summary').append(recordNode('p',`${metric.label}：${metric.value} ${metric.unit}`));
    }
    $('records-list').replaceChildren();
    for (const row of result.records) {
      const card=document.createElement('article');card.className='school-record';
      card.append(recordNode('strong',row.begin_time||'时间未知'));
      card.append(recordNode('p',`${row.distance_km===null?'—':row.distance_km} 公里 · ${row.duration||'时长未知'} · ${row.status_label}`));
      if(row.valid_distance_km!==null) card.append(recordNode('p',`学校返回有效里程：${row.valid_distance_km} 公里`));
      if(row.end_time) card.append(recordNode('p',`结束：${row.end_time}`));
      if(row.reason) card.append(recordNode('p',`学校说明：${row.reason}`));
      $('records-list').append(card);
    }
    if(!result.records.length) $('records-list').append(recordNode('p','学校本学期未返回运动记录。'));
  } catch(error) {
    $('records-info').textContent=`查询未成功：${error.message} 已显示的旧结果不代表当前状态。`;
  } finally {
    recordsBusy=false;
    $('records-refresh').disabled=false;
    $('records-prev').disabled=recordsPage<=1;
    $('records-next').disabled=recordsPage>=recordsPages;
  }
}
$('records-refresh').onclick=()=>loadRecords(1,true);
$('records-prev').onclick=()=>loadRecords(recordsPage-1);
$('records-next').onclick=()=>loadRecords(recordsPage+1);
