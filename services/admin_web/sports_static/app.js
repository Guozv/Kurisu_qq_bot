"use strict";
const $ = id => document.getElementById(id);
const field = (form, name) => $(form).elements.namedItem(name);
const states = {accepted:'提交成功', invalid:'记录无效', uncertain:'结果待确认，请核对学校记录',
  sensor_failed:'提交成功', failed:'明确未提交', queued:'排队中', running:'处理中', cancelled:'已取消'};
let routeEpoch=0, routeKey='';
let csrf='', latestMe=null, setupToken='', draft=null, confirming=false, loginId='';
let stateTimer=null, loginTimer=null, refreshBusy=false, loginBusy=false;
let jobsPage=1, jobsPages=1, recordsPage=1, recordsPages=1, recordsBusy=false;
let reviewsBusy=false;
const cancelling=new Set();
function say(text) { $('status').textContent=text; }
function when(value) { return value ? new Date(value*1000).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai'}) : '—'; }
function node(tag,text) { const n=document.createElement(tag); n.textContent=text; return n; }
function jobLabel(job) {
  return (states[job.state]||job.state)+(job.review?' · 学校审核：'+job.review.label:
    ['accepted','sensor_failed'].includes(job.state)?' · 学校审核待查询':'');
}
function clearDraft() { draft=null; $('upload-preview').hidden=true; }
function showLogin() {
  routeEpoch++; routeKey=""; $("route-dialog").close(); $("route-large").removeAttribute("src"); $("route-image").removeAttribute("src"); $("route-enlarge").hidden=true;
  clearInterval(stateTimer); clearInterval(loginTimer); latestMe=null; csrf=''; loginId=''; setupToken='';
  $('panel').hidden=true; $('web-logout').hidden=true; $('setup-panel').hidden=true; $('web-login-panel').hidden=false;
  clearDraft(); for(const id of ['profile','login','challenge','password-form']) $(id).reset();
  $('challenge').hidden=true; $('captcha').removeAttribute('src');
  for(const id of ['jobs','job-detail','records-list','records-summary']) $(id).replaceChildren();
  for(const id of ['summary','quota','schedule-state','backend-state']) $(id).textContent='';
  $('records-info').textContent='校园登录后可查询。'; jobsPage=1; recordsPage=1;
  $('reviews-info').textContent='校园登录后可查询待审核结果。';
}
async function api(path,data) {
  const controller=new AbortController();
  const timeout=setTimeout(()=>controller.abort(),['check','records','reviews','availability'].includes(path)?85000:15000);
  try {
    const r=await fetch('/sports/api/'+path,{method:data===undefined?'GET':'POST',credentials:'same-origin',
      headers:{'Content-Type':'application/json','X-CSRF-Token':csrf},
      body:data===undefined?undefined:JSON.stringify(data),signal:controller.signal});
    let value; try { value=await r.json(); } catch { throw Error('服务返回异常，请稍后重试。'); }
    if(!r.ok) {
      const error=Error(typeof value.detail==='string'?value.detail:'操作失败，请稍后重试。'); error.code=value.code;
      if(error.code==='web_session_expired') showLogin();
      if(error.code==='campus_login_required') {
        $('campus-alert').hidden=false; $('campus-alert').textContent='校园认证已失效，请在下方重新完成校园登录。网页登录仍有效。';
      }
      throw error;
    }
    return value;
  } catch(error) {
    if(error.name==='AbortError') throw Error('请求超时。涉及提交时请先查看任务列表，不要重复确认。');
    if(error instanceof TypeError) throw Error('网络连接失败，请检查网络后重试。');
    throw error;
  } finally { clearTimeout(timeout); }
}
function canCampus() { return latestMe && latestMe.enabled && latestMe.profile.token_exp>Date.now()/1000; }
function scheduleControls() {
  const mode=field('schedule-form','mode').value;
  $('fixed-controls').hidden=mode!=='fixed'; $('random-controls').hidden=mode!=='random';
}
function render(me,fill) {
  latestMe=me; csrf=me.csrf; const p=me.profile, s=me.schedule;
  $('panel').hidden=false; $('web-login-panel').hidden=true; $('setup-panel').hidden=true; $('web-logout').hidden=false;
  if(fill) {
    for(const k of ['name','route','distance']) field('profile',k).value=p[k];
    field('schedule-form','mode').value=!s.enabled?'off':s.mode;
    if(s.mode==='random') {
      const parts=s.clock.split('-'); field('schedule-form','start').value=parts[0]; field('schedule-form','end').value=parts[1];
    } else field('schedule-form','fixed').value=s.clock;
    scheduleControls();
  }
  const valid=p.token_exp>Date.now()/1000;
  $('summary').textContent='QQ '+me.qq+' · '+(p.masked||'校园账号未登录')+' · 校园认证'+(valid?'未过期，可自检':'需重新登录')+' · 网页会话至 '+when(me.session_expires);
  $('quota').textContent=me.today.day+'：'+(me.today.occupied?'已有任务 #'+me.today.job.id+'（'+(states[me.today.job.state]||me.today.job.state)+'）；可选择其他运动日期。':'今日尚无上传任务。');
  $('backend-state').textContent='校园跑后台：'+(me.backend.fresh?'运行中':'状态待确认')+'。QQ 离线不会阻止网页操作。';
  $('feature-alert').hidden=me.enabled; $('campus-alert').hidden=valid;
  $('feature-alert').textContent=me.maintenance?'校园跑正在更新。网页登录仍有效，稍后即可继续操作。':'校园跑功能已由管理员关闭。可查看本地任务及管理网页密码，其他操作暂不可用。';
  $('campus-alert').textContent='校园认证尚未建立或已失效，请在下方重新完成校园登录。网页登录仍有效。';
  $('schedule-state').textContent='当前定时：'+(!s.enabled?'关闭':s.mode==='random'?'每日随机 '+s.clock:'每天 '+s.clock)+'（北京时间）'
    +(s.planned_at?'；今日计划 '+when(s.planned_at):'')+'；状态：'+({off:'关闭',fixed:'固定时间',pending:'等待执行',queued:'排队中',running:'执行中',handled:'今日已处理',tomorrow:'明日起执行',waiting_plan:'等待生成计划'}[s.today_state]||s.today_state);
  document.querySelectorAll('[data-feature]').forEach(n=>n.disabled=!me.enabled);
  $('old-password-row').hidden=!me.has_password;
  const uploadBlock=!me.enabled?(me.maintenance?'校园跑正在更新，请稍后再操作。':'校园跑功能已关闭。'):
    !valid?'校园认证尚未建立或已失效，请先完成下方校园登录。':
    !p.configured?'请先保存姓名、路线和距离。':'';
  $('upload-preview-button').disabled=Boolean(uploadBlock);
  $('upload-preview-button').textContent='核对上传信息';
  $('upload-block-reason').hidden=!uploadBlock;$('upload-block-reason').textContent=uploadBlock;
  $('check').disabled=!canCampus(); $('records-refresh').disabled=!canCampus()||recordsBusy;
  $('reviews-refresh').disabled=!canCampus()||reviewsBusy;
  if(draft) {
    const seconds=Math.max(0,Math.ceil(draft.expires_at-Date.now()/1000));
    $('preview-deadline').textContent=seconds?'本次预览剩余 '+seconds+' 秒有效。':'本次预览已过期，请重新核对。';
    $('upload-confirm').disabled=confirming||!seconds||!canCampus();
  }
}
async function loadJobs(page=jobsPage,data=null) {
  if(!latestMe) return;
  const result=data||await api('jobs?page='+page); jobsPage=result.page; jobsPages=result.pages;
  $('jobs').replaceChildren();
  for(const job of result.jobs) {
    const card=node('article',''); card.className='job-card';
    card.append(node('strong','#'+job.id+' · '+jobLabel(job)));
    card.append(node('p','运动日期 '+(job.record_day||job.day)+' · 提交于 '+when(job.created)));
    if(job.result&&job.result!=='学校审核结果请在校园跑应用查看。') card.append(node('p',job.result));
    if(job.review) {
      card.append(node('p','学校查询时间：'+when(job.review.checked_at)+'（北京时间）'));
      if(job.review.reason)card.append(node('p','学校说明：'+job.review.reason));
    }
    const actions=node('div',''); actions.className='actions';
    const detail=node('button','查看处理记录'); detail.type='button'; detail.className='quiet';
    detail.onclick=async()=>{try {
      const j=await api('jobs/'+job.id);
      $('job-detail').hidden=false; $('job-detail').textContent='任务 #'+j.id+'\n状态：'+jobLabel(j)+'\n阶段：'+j.stage+'\n创建：'+when(j.created)+'\n更新：'+when(j.updated)+'\n结果：'+(j.result||'暂无额外说明')+(j.review?'\n学校查询时间：'+when(j.review.checked_at)+'\n学校说明：'+(j.review.reason||'无'):'');
    } catch(e){say(e.message);} };
    actions.append(detail);
    const route=node('button','查看轨迹'); route.type='button'; route.className='quiet';
    route.onclick=()=>showRoute(job.id); actions.append(route);
    if(latestMe.enabled&&(job.state==='queued'||job.state==='running'&&!['submitting','main_accepted','main_invalid'].includes(job.stage))) {
      const cancel=node('button','取消任务'); cancel.type='button'; cancel.className='quiet'; cancel.disabled=cancelling.has(job.id);
      cancel.onclick=async()=>{cancelling.add(job.id);cancel.disabled=true;try {
        await api('jobs/'+job.id+'/cancel',{});say('任务 #'+job.id+' 已取消。');await refresh(false);
      } catch(e){say(e.message);} finally{cancelling.delete(job.id);} };
      actions.append(cancel);
    }
    card.append(actions); $('jobs').append(card);
  }
  if(!result.jobs.length) $('jobs').append(node('p','暂无任务。'));
  $('jobs-page').textContent='第 '+jobsPage+'/'+jobsPages+' 页 · 共 '+result.total+' 条';
  $('jobs-prev').disabled=jobsPage<=1; $('jobs-next').disabled=jobsPage>=jobsPages;
}
async function refresh(fill=false) {
  if(refreshBusy) return;
  refreshBusy=true;
  try {
    const me=await api('me'); render(me,fill);
    const key=me.profile.route+':'+me.profile.distance;
    if(key!==routeKey){routeKey=key;loadRoute().catch(e=>{$('route-info').textContent=e.message;});}
    if(jobsPage===1) await loadJobs(1,{jobs:me.jobs,page:1,pages:me.jobs_pages,total:me.jobs_total});
    else await loadJobs(jobsPage);
  } finally { refreshBusy=false; }
  if(fill)await refreshReviews();
}
async function refreshReviews() {
  if(reviewsBusy||!canCampus())return;
  reviewsBusy=true;$('reviews-refresh').disabled=true;$('reviews-info').textContent='正在向学校查询待审核任务…';
  try {
    const r=await api('reviews',{});await loadJobs(jobsPage);
    $('reviews-info').textContent=!r.pending?'没有需要重新查询的待审核任务；已确认结果保留。':
      '已核对 '+r.updated+' 条待审核任务'+(r.checked_at?'；查询时间：'+when(r.checked_at)+'（北京时间）':'')+
      (r.unmatched?'；'+r.unmatched+' 条未能唯一匹配，保持待核对，不推断审核结果。':'。');
  }catch(e){$('reviews-info').textContent='审核结果刷新失败：'+e.message+'。下方已有结果为上次查询，不代表最新状态。';}
  finally{reviewsBusy=false;$('reviews-refresh').disabled=!canCampus();}
}
$('reviews-refresh').onclick=()=>refreshReviews();
function startStatePoll() {
  clearInterval(stateTimer);
  stateTimer=setInterval(()=>{if(!document.hidden&&latestMe) refresh(false).catch(e=>say(e.message));},5000);
}
$('web-login-form').onsubmit=async e=>{
  e.preventDefault();const b=e.target.querySelector('button');b.disabled=true;
  const password=field('web-login-form','password').value, qq=field('web-login-form','qq').value.trim();
  field('web-login-form','password').value='';
  try {await api('auth/login',{qq,password});await refresh(true);startStatePoll();say('网页登录成功。');}
  catch(error){say(error.message);} finally{b.disabled=false;}
};
$('setup-form').onsubmit=async e=>{
  e.preventDefault();const password=field('setup-form','password').value, repeat=field('setup-form','repeat').value;
  if(password!==repeat){say('两次网页密码不一致。');return;}
  const b=e.target.querySelector('button');b.disabled=true;const token=setupToken;e.target.reset();
  try {await api('auth/setup',{token,password});setupToken='';await refresh(true);startStatePoll();say('网页密码已设置，可以随时使用QQ号和网页密码直接登录。');}
  catch(error){say(error.message);} finally{b.disabled=false;}
};
$('web-logout').onclick=async()=>{try {await api('auth/logout',{});showLogin();say('已退出个人网页登录。');} catch(e){say(e.message);} };
async function saveProfile() {
  const name=field('profile','name').value.trim(), route=field('profile','route').value, distance=Number(field('profile','distance').value);
  if(!name||name.length>40) throw Error('请填写1–40字的姓名。');
  if(!Number.isInteger(distance)||distance<2000||distance>10000) throw Error('距离请填写2000–10000米的整数，例如2050。');
  await api('profile',{name,route,distance});clearDraft();await refresh(false);
}
$('profile').onsubmit=async e=>{e.preventDefault();const b=e.target.querySelector('button');b.disabled=true;try{await saveProfile();say('个人参数已保存。');}catch(error){say(error.message);}finally{b.disabled=false;}};
async function pollSchool() {
  if(loginBusy||!loginId||!latestMe) return;loginBusy=true;
  try {
    const r=await api('login/state',{id:loginId});
    say(r.message||({running:'校园登录处理中…',captcha:'请输入下方图片验证码。',dynamic:'请输入企业微信动态验证码。'}[r.status]||r.status));
    $('challenge').hidden=!['captcha','dynamic'].includes(r.status);$('prompt').textContent=r.status==='dynamic'?'企业微信动态验证码':'图片验证码';
    $('captcha').hidden=!r.image;if(r.image)$('captcha').src='data:image/png;base64,'+r.image;
    if(['ok','error'].includes(r.status)) {
      clearInterval(loginTimer);loginId='';$('login').querySelector('button').disabled=false;
      if(r.status==='ok'){await refresh(false);say('校园账号登录成功。可先进行只读自检。');}
    }
  } catch(error){clearInterval(loginTimer);$('login').querySelector('button').disabled=false;say(error.message);}
  finally{loginBusy=false;}
}
$('login').onsubmit=async e=>{
  e.preventDefault();const b=e.target.querySelector('button'),username=field('login','username').value.trim(),password=field('login','password').value;
  if(!username||username.length>64||/[\s\u0000-\u001f\u007f]/.test(username)){say('请填写完整学号，保留 U 等字母前缀。');return;}
  if(!password||password.length>256){say('请填写校园密码。');return;}
  b.disabled=true;field('login','password').value='';
  try {
    say('正在保存参数并开始校园认证…');await saveProfile();const data={username,password};
    let result;try{result=await api('login',data);}finally{data.password='';}
    loginId=result.id;clearInterval(loginTimer);loginTimer=setInterval(pollSchool,2000);await pollSchool();
  }catch(error){say(error.message);b.disabled=false;}
};
$('challenge').onsubmit=async e=>{
  e.preventDefault();const answer=field('challenge','answer').value.trim(),b=e.target.querySelector('button');
  if(!answer){say('请填写验证码。');return;}b.disabled=true;
  try{await api('login/state',{id:loginId,answer});field('challenge','answer').value='';$('challenge').hidden=true;say('验证码已提交，正在验证…');}
  catch(error){say(error.message);}finally{b.disabled=false;}
};
$('check').onclick=async()=>{
  $('check').disabled=true;
  try{say('正在进行只读自检…');const r=await api('check',{});say(r.message+(r.in_sport_time===false?' 当前不在允许运动时段。':''));await refresh(false);}
  catch(e){say(e.message);}finally{$('check').disabled=!canCampus();}
};
$('upload-form').onsubmit=async e=>{
  e.preventDefault();const b=$('upload-preview-button');b.disabled=true;
  try{
    const day=$('upload-end').value.slice(0,10)||latestMe.today.day;
    say('正在检查 '+day+' 是否已有学校记录…');
    const available=await api('availability',{record_day:day});
    if(!available.available)throw Error('运动日期 '+day+' 在学校已有记录，不能重复上传。');
    draft=await api('uploads/preview',{end_time:$('upload-end').value});
    $('preview-content').textContent='账号：'+draft.account+'\n提交日：'+draft.submission_day+'（北京时间）\n路线：'+draft.route_label+'\n距离：'+draft.distance+'米\n运动结束时间：'+(draft.end_time||'默认运动记录时间')+'\n确认后立即排队上传。';
    $('upload-preview').hidden=false;render(latestMe,false);say('请核对信息，确认后立即上传。');
  }catch(error){clearDraft();say(error.message);}finally{if(latestMe)render(latestMe,false);}
};
$('upload-dismiss').onclick=()=>clearDraft();
$('upload-confirm').onclick=async()=>{
  if(!draft||confirming)return;confirming=true;$('upload-confirm').disabled=true;
  try{const r=await api('uploads/confirm',{confirmation:draft.confirmation});clearDraft();jobsPage=1;say('校园跑任务 #'+r.job_id+' 已排队，可在下方查看结果。');await refresh(false);}
  catch(error){clearDraft();say(error.message+' 请先查看任务列表，勿重复确认。');await refresh(false).catch(()=>{});}
  finally{confirming=false;}
};
field('schedule-form','mode').onchange=scheduleControls;
$('schedule-form').onsubmit=async e=>{
  e.preventDefault();const mode=field('schedule-form','mode').value,b=e.target.querySelector('button');
  const data={enabled:mode!=='off'};if(mode==='fixed')data.clock=field('schedule-form','fixed').value;
  if(mode==='random')data.clock=field('schedule-form','start').value+'-'+field('schedule-form','end').value;
  b.disabled=true;try{await api('schedule',data);await refresh(false);say('定时设置已保存。');}catch(error){say(error.message);}finally{b.disabled=false;}
};
$('jobs-prev').onclick=()=>loadJobs(jobsPage-1).catch(e=>say(e.message));
$('jobs-next').onclick=()=>loadJobs(jobsPage+1).catch(e=>say(e.message));
$('password-form').onsubmit=async e=>{
  e.preventDefault();const password=field('password-form','password').value;
  if(password!==field('password-form','repeat').value){say('两次网页密码不一致。');return;}
  const old_password=field('password-form','old_password').value,b=e.target.querySelector('button');b.disabled=true;
  try{await api('auth/password',{old_password,password});e.target.reset();showLogin();say('网页密码已保存，旧会话已退出，请重新登录。');}
  catch(error){say(error.message);}finally{b.disabled=false;}
};
async function loadRecords(page=1,refreshData=false) {
  if(recordsBusy||!canCampus())return;recordsBusy=true;
  for(const id of ['records-refresh','records-prev','records-next'])$(id).disabled=true;
  $('records-info').textContent='正在向学校查询本学期记录…';
  try{
    const r=await api('records',{page,refresh:refreshData});recordsPage=r.page;recordsPages=r.pages;
    $('records-info').textContent='本学期：'+r.term.name+'（'+r.term.start.slice(0,10)+' 至 '+r.term.end.slice(0,10)+'）；共 '+r.total+' 条；查询时间：'+when(r.checked_at)+'（北京时间）'+(r.cached?'，最近缓存':'')+(r.notices||[]).join(' ');
    $('records-page').textContent='第 '+r.page+'/'+r.pages+' 页';
    $('records-summary').replaceChildren();$('records-list').replaceChildren();
    if(r.summary){$('records-summary').append(node('strong',r.summary.tips||'本学期汇总'));for(const metric of r.summary.metrics)$('records-summary').append(node('p',metric.label+'：'+metric.value+' '+metric.unit));}
    for(const row of r.records){
      const card=node('article','');card.className='school-record';card.append(node('strong',row.begin_time||'时间未知'));
      card.append(node('p',(row.distance_km===null?'—':row.distance_km)+' 公里 · '+(row.duration||'时长未知')+' · '+row.status_label));
      if(row.valid_distance_km!==null)card.append(node('p','有效里程：'+row.valid_distance_km+' 公里'));
      if(row.end_time)card.append(node('p','结束：'+row.end_time));if(row.reason)card.append(node('p','学校说明：'+row.reason));$('records-list').append(card);
    }
    if(!r.records.length)$('records-list').append(node('p','本学期暂无记录。'));
  }catch(e){$('records-info').textContent='查询未成功：'+e.message+'。旧结果不代表当前状态。';}
  finally{recordsBusy=false;$('records-refresh').disabled=!canCampus();$('records-prev').disabled=!canCampus()||recordsPage<=1;$('records-next').disabled=!canCampus()||recordsPage>=recordsPages;}
}
$('records-refresh').onclick=()=>loadRecords(1,true);
$('records-prev').onclick=()=>loadRecords(recordsPage-1);
$('records-next').onclick=()=>loadRecords(recordsPage+1);
document.addEventListener('visibilitychange',()=>{if(!document.hidden&&latestMe)refresh(false).catch(e=>say(e.message));});
(async()=>{
  const params=new URLSearchParams(location.hash.slice(1)),setup=params.get('setup'),token=params.get('token');
  history.replaceState(null,'',location.pathname);
  try{
    if(setup){setupToken=setup;const info=await api('auth/setup/info',{token:setup});$('setup-account').textContent='为 QQ '+info.qq+' '+(info.purpose==='reset'?'重置':'设置')+'独立网页密码。';$('setup-panel').hidden=false;say('请设置仅用于校园跑网页的密码。');return;}
    if(token)await api('exchange',{token});
    await refresh(true);startStatePoll();say('个人管理页已就绪。');
  }catch(error){showLogin();say(error.message);}
})();


function routeSummary(r) {
  const ver='模板 '+(r.route_version||r.version)+(r.generator_version?' · 生成 '+r.generator_version:'');
  return r.title+' · '+r.distance_m+' 米'+(r.historical?'':' · 基础路径 '+r.lap_m+' 米')+' · '+ver+'。'+r.description+
    (r.timestamp?' 记录时间：'+r.timestamp+'（北京时间）':'')+(r.status?' 状态：'+r.status:'');
}
async function routeImage(url) {
  const response=await fetch(url,{credentials:'same-origin',cache:'no-store'});
  if(!response.ok){if(response.status===401)showLogin();throw Error('路线图片暂不可用，请刷新重试。');}
  const blob=await response.blob();
  if(!blob.type.startsWith('image/'))throw Error('路线图片格式异常。');
  return new Promise((resolve,reject)=>{const reader=new FileReader();reader.onload=()=>resolve(reader.result);reader.onerror=()=>reject(Error('图片读取失败'));reader.readAsDataURL(blob);});
}
async function loadRoute() {
  const epoch=++routeEpoch;
  $('route-info').textContent='正在读取当前路线…';$('route-enlarge').hidden=true;
  const info=await api('route');const src=await routeImage('/sports/api/route/image');
  if(epoch!==routeEpoch||!latestMe)return;
  $('route-info').textContent=routeSummary(info);$('route-image').src=src;$('route-enlarge').hidden=false;
}
let historyEpoch=0;
async function showRoute(jobId=null) {
  const epoch=++historyEpoch;
  $('route-large').hidden=true;$('route-large').removeAttribute('src');$('route-detail').textContent='正在读取路线…';$('route-dialog').showModal();
  try {
    const path=jobId===null?'route':'jobs/'+jobId+'/route';
    const info=await api(path);const src=await routeImage('/sports/api/'+path+'/image');
    if(epoch!==historyEpoch||!latestMe||!$('route-dialog').open)return;
    $('route-detail').textContent=routeSummary(info);$('route-large').src=src;$('route-large').hidden=false;
  }catch(e){if(epoch===historyEpoch)$('route-detail').textContent=e.message;}
}
$('route-refresh').onclick=()=>loadRoute().catch(e=>{$('route-info').textContent=e.message;});
$('route-enlarge').onclick=()=>showRoute();
$('route-close').onclick=()=>{historyEpoch++;$('route-dialog').close();$('route-large').removeAttribute('src');};
