"use strict";
window.KurisuXhs=(()=>{
  const U=window.KurisuUI;
  const path='connections/xhs';
  const get=()=>U.api(path);
  const post=async payload=>(await request('/api/workspace/'+path,{
    method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload),
    timeoutMs:payload.action==='preview'?145000:60000,keepalive:payload.action==='close'
  })).json();
  const status=s=>s.expired?'登录已过期':!s.connected?'未登录':s.accepted?'已验证':'已登录 · 待验证';
  const ready=s=>s.connected&&!s.expired;
  const badge=s=>U.badge(status(s),ready(s),s.expired);
  function panel(...args){
    const card=U.card(...args);
    card.classList.add('xhs-panel');
    return card;
  }
  async function summary(row,live){
    try{
      const s=await get();
      if(live())row.actions.prepend(badge(s));
    }catch{if(live())row.actions.prepend(U.badge('暂不可用',false,true));}
  }

  function dialog(title,live){
    const d=U.dialog(title);
    d.element.classList.add('xhs-panel');
    d.active=()=>live()&&d.element.open&&d.element.isConnected;
    const end=()=>{d.body.replaceChildren();d.footer.replaceChildren();d.element.close();};
    const timer=setTimeout(end,600000);
    // The shared logout handler removes dialogs directly when the session expires.
    const observer=new MutationObserver(()=>{if(!d.element.isConnected)end();});
    observer.observe(document.body,{childList:true});
    window.addEventListener('pagehide',end,{once:true});
    d.element.addEventListener('close',()=>{
      clearTimeout(timer);
      observer.disconnect();
      window.removeEventListener('pagehide',end);
      d.body.replaceChildren();
      d.footer.replaceChildren();
    },{once:true});
    return d;
  }

  function login(s,live,refresh){
    const d=dialog('小红书扫码登录',live);
    const message=U.node('p','正在获取二维码…','hub-phase');
    message.setAttribute('role','status');
    const box=U.node('div',undefined,'hub-code');
    d.body.append(message,box,U.node('p','只在小红书 App 内确认。若要求其他验证，请在官方应用处理。扫码窗口最多保留 10 分钟。','muted'));
    let flow='',nonce=s.nonce,timer;
    function erase(){
      box.querySelector('img')?.removeAttribute('src');
      box.replaceChildren();
    }
    function close(){
      clearTimeout(timer);
      erase();
      if(flow)post({action:'close',flow}).catch(()=>{});
      flow='';
    }
    window.addEventListener('pagehide',close,{once:true});
    d.element.addEventListener('close',()=>{
      window.removeEventListener('pagehide',close);
      close();
      if(live())refresh().catch(()=>{});
    },{once:true});
    async function run(action){
      clearTimeout(timer);
      if(!d.active())return close();
      if(action!=='poll')erase();
      d.footer.replaceChildren();
      try{
        const result=await post({action,nonce,...(flow?{flow}:{}),...(action==='poll'?{}:{approved:true})});
        flow=result.flow||'';
        nonce=result.nonce;
        if(!d.active())return close();
        if(result.phase!=='waiting')erase();
        if(result.phase==='verified'){
          message.textContent='登录成功。请继续验证笔记和模拟回复。';
          d.footer.append(U.button('完成',()=>d.element.close(),{primary:true}));
          return;
        }
        if(result.phase==='waiting'){
          message.textContent='请使用小红书 App 扫码并确认登录。';
          const src='data:image/png;base64,'+result.qr;
          if(box.firstChild?.src!==src){
            erase();
            const img=U.node('img');
            img.alt='小红书登录二维码';
            img.src=src;
            box.append(img);
          }
        }else{
          message.textContent={confirm:'已扫码，等待手机确认。',expired:'二维码已过期，请刷新。',challenge:'小红书要求额外验证，已暂停登录。请在官方 App 内处理。群里可补发原帖截图继续提问。'}[result.phase];
        }
        d.footer.append(U.button('刷新二维码',()=>run('refresh')));
        if(['waiting','confirm'].includes(result.phase))timer=setTimeout(()=>run('poll'),2000);
      }catch(e){
        close();
        if(d.active())message.textContent=e.message;
      }
    }
    run('start');
  }

  async function preview(s,url,backend,live,refresh){
    const d=dialog('笔记与模拟回复',live);
    const message=U.node('p','正在读取笔记并生成模拟回复，预计最多需要两分钟。');
    message.setAttribute('role','status');
    d.body.append(message);
    d.element.addEventListener('close',()=>{if(live())refresh().catch(()=>{});},{once:true});
    try{
      const r=await post({action:'preview',nonce:s.nonce,url,backend});
      if(!d.active())return;
      message.textContent=r.status||'';
      if(!r.ok)return;
      d.body.append(U.node('h3',r.title||'无标题笔记'),
        U.node('p','正文 '+r.chars+' 字 · 可见评论 '+r.comments+' 条 · 图片 '+r.images+' 张'+(r.truncated?' · 内容已截断':''),'muted'),
        U.node('h3',(backend==='gpt'?'GPT':'DeepSeek')+' 模拟回复 · 未发送'),
        U.node('p',r.answer,'xhs-answer'));
      if(r.proof){
        d.body.append(U.node('p','确认后将为以下 '+r.allowed.length+' 个已授权群开启登录态补充读取。以后新增的群默认关闭。'),
          U.node('p',r.allowed.join('、')||'暂无已授权群','muted'));
        d.footer.append(U.button('确认并为当前授权群启用登录态',async()=>{
          try{
            await post({action:'accept',proof:r.proof,confirmed:true});
            if(d.active()){
              d.element.close();
              U.notice('验证已通过，已为 '+r.allowed.length+' 个群开启登录态补充读取。');
            }
          }catch(e){d.error.textContent=e.message;}
        },{primary:true}));
      }else if(!s.accepted){
        d.body.append(U.node('p','此预览未完成启用验证。请使用「验证原群分享」核对指定笔记。'));
      }
    }catch(e){if(d.active())message.textContent=e.message;}
  }

  async function render(root,live){
    let version=0;
    async function refresh(){
      const seq=++version;
      const s=await get();
      if(!live()||seq!==version)return;
      const head=panel('小红书','无需登录的公开资料仍可直接读取。开启登录态后，群成员明确 @ 机器人提问时，可用当前账号补充读取公开笔记、图片和可见评论。重新登录后需要再次验证和确认群范围。');
      const row=U.row(status(s),s.updated?'上次更新 · '+U.stamp(s.updated):'请先使用小红书 App 扫码。');
      async function act(action,extra={}){
        try{
          await post({action,nonce:s.nonce,...extra});
          if(live()&&action==='check')U.notice('登录状态正常。');
        }finally{if(live())await refresh();}
      }
      row.actions.append(U.button(s.connected||s.expired?'重新扫码':'扫码登录',()=>login(s,live,refresh),{primary:!ready(s)}));
      if(ready(s))row.actions.append(U.button('检查登录',()=>act('check')));
      if(s.connected||s.expired)row.actions.append(U.button('撤销授权',()=>{
        if(confirm('停止所有群使用此登录态，并删除保存的会话？无需登录的公开资料仍可读取。'))return act('revoke',{confirmed:true});
      },{danger:true}));
      head.append(row.element);
      if(s.pending)head.append(U.node('p','旧登录已停用，仍需删除隔离服务中的会话。'),U.button('重试删除',()=>act('cleanup')));
      head.append(U.button('刷新状态',refresh));
      const test=panel('只读验证','模型会接收读取到的笔记内容并生成模拟回复。验证不会向群内发消息，也不会自动为群启用登录态。');
      const fields=U.node('div',undefined,'workspace-form');
      const link=U.field(fields,'其他笔记链接（可选）','note','','url');
      link.autocomplete='off';link.spellcheck=false;link.maxLength=2048;
      link.placeholder='https://xhslink.com/…';
      const model=U.select(fields,'模拟回复模型','backend',[['gpt','GPT'],['deepseek','DeepSeek']],'gpt');
      const bar=U.node('div',undefined,'control-actions');
      const read=custom=>{
        const url=custom?link.value.trim():'';
        if(custom&&!url){link.focus();return;}
        link.value='';
        return preview(s,url,model.value,live,refresh);
      };
      bar.append(U.button('验证原群分享',()=>read(false),{primary:true,disabled:!ready(s)}),
        U.button('预览输入的链接',()=>read(true),{disabled:!ready(s)}));
      test.append(fields,bar);
      const groups=panel('登录态使用范围',s.accepted?'已开启 '+s.groups.length+' / '+s.allowed.length+' 个授权群。新增群默认关闭。':'验证成功并确认后，才会为当前授权群启用登录态。');
      for(const gid of s.allowed){
        const r=U.row('群 '+gid);
        r.actions.append(U.badge(s.groups.includes(gid)?'已开启':'已关闭',s.groups.includes(gid)),U.link('本群设置与统计','#group/'+gid+'/settings'));
        groups.append(r.element);
      }
      root.replaceChildren(head,test,groups);
    }
    await refresh();
  }

  async function group(root,gid){
    const card=panel('小红书笔记');
    root.append(card);
    const link=U.link('管理小红书连接','#global/connections/xhs');
    async function refresh(){
      const s=await get();
      if(!card.isConnected)return;
      card.replaceChildren(U.node('h2','小红书笔记'),badge(s));
      if(ready(s)&&s.accepted&&s.allowed.includes(gid)){
        card.append(U.toggle('本群允许使用小红书登录态',s.groups.includes(gid),async enabled=>{
          try{await post({action:'group',nonce:s.nonce,group:gid,enabled});}
          finally{await refresh();}
        },'仅在群成员明确 @ 机器人提问时，用登录态补充读取公开内容。关闭后仍可读取无需登录的公开资料。新授权群默认关闭。'));
      }else card.append(U.node('p','当前仅可读取无需登录的公开资料。要补充读取，请在账号连接中完成扫码、只读验证和启用确认。','muted'));
      const m=s.metrics[gid];
      if(m){
        const stats=U.node('details');
        stats.append(U.node('summary','本群读取统计（含公开读取）· 成功 '+m.successes+' / '+m.attempts+' 次'),
          U.node('p','累计评论 '+m.comments+' 条 · 图片 '+m.images+' 张 · 平均耗时 '+(m.attempts?Math.round(m.elapsed_ms/m.attempts)+' ms':'—')));
        const reasons={login:'未登录',expired:'登录过期',unavailable:'不可用',restricted:'访问受限',unverified:'未验证',challenge:'需要验证',timeout:'超时',model:'模型异常',blocked:'策略拦截',closed:'会话关闭',busy:'服务忙碌',changed:'页面变化'};
        const lines=Object.entries(reasons).filter(([k])=>m.failures[k]).map(([k,v])=>v+' '+m.failures[k]);
        if(lines.length)stats.append(U.node('p',lines.join(' · '),'muted'));
        card.append(stats);
      }
      card.append(link);
    }
    try{await refresh();}catch{card.append(U.node('p','连接状态暂不可用。'),link);}
  }
  return {summary,render,group};
})();
