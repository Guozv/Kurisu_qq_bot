"use strict";
window.KurisuConnections=(()=>{
  const U=window.KurisuUI;
  const labels={gmail:'Gmail',chatgpt:'ChatGPT',pixiv:'Pixiv'};
  const help={
    gmail:'本机浏览器打开 Google 只读授权。会影响邮件查询、巡查和转发，不改变现有转发开关。',
    chatgpt:'在本机浏览器登录，授权交给机器人自己的连接服务，供聊天和研究使用。',
    pixiv:'在专用窗口登录后，手动选择仅含 Pixiv 的 Netscape 格式文件。仅传递必要登录数据，验证成功后更新下载服务。'
  };
  const states={waiting:'等待本机助手',opening:'正在建立连接',browser:'等待本人授权',checking:'正在核验',
    expired:'登录已超时',success:'最近验证成功',failed:'验证失败，请检查授权和网络',cancelled:'已取消',
    uncertain:'结果不明，请先检查连接',disconnected:'已断开',local_only:'已移除本地授权，服务商处的授权请在原站核对'};
  const post=async payload=>(await request('/api/workspace/connections',{method:'POST',timeoutMs:65000,
    headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)})).json();
  async function render(root,live){
    if(U.state.route.page==='xhs')return window.KurisuXhs.render(root,live);
    let epoch=0,timer=null;
    const links=new Map();
    const intro=U.card('账号与连接','QQ、HUB 和小红书使用扫码登录。其他账号由本机助手打开，授权后电脑可以关机。');
    const qq=U.row('QQ','QQ 客户端与扫码');
    qq.actions.append(U.link('状态与扫码','#global/status'));intro.append(qq.element);
    const site=U.row('华科 HUB','企业微信扫码 · 教务通知、课表、考试、成绩和学分');
    site.actions.append(U.link('登录与检查','#global/agent/sites'));intro.append(site.element);
    const xhs=U.row('小红书','扫码连接 · 使用登录态补充读取公开笔记和可见评论');
    xhs.actions.append(U.link('登录与验证','#global/connections/xhs'));
    xhs.element.classList.add('xhs-panel');
    intro.append(xhs.element);
    window.KurisuXhs.summary(xhs,live);
    const cards=U.node('div');
    const guide=U.card('本机登录助手','首次在 Windows + WSL 安装一次。点击「在本机登录」后允许浏览器打开 Kurisu，核对服务与目标服务器。');
    guide.append(U.node('p','没有弹窗时请检查浏览器是否允许打开外部应用，或运行本机 KurisuLogin.exe --doctor。关掉登录窗口后可在此点「取消」。请求最长有效 10 分钟，手机可继续使用扫码入口。','muted'));
    root.replaceChildren(intro,cards,guide);
    U.api('agent/sites').then(info=>{
      if(live())site.actions.prepend(U.badge(info.available?('已授权 '+new Set(info.accounts.filter(x=>x.status==='active').flatMap(x=>x.targets)).size+' / 5'):'读取服务离线',info.available,!info.available));
    }).catch(()=>{if(live())site.actions.prepend(U.badge('状态待检查',false,true));});
    request('/api/status').then(r=>r.json()).then(r=>{
      if(live())qq.actions.prepend(U.badge(r.ready?'在线':'待检查',!!r.ready,!r.ready));
    }).catch(()=>{if(live())qq.actions.prepend(U.badge('暂不可用',false,true));});
    async function refresh(){
      clearTimeout(timer);
      const version=++epoch;
      const result=await U.api('connections');
      if(!live()||version!==epoch)return;
      const fragment=document.createDocumentFragment();
      let pending=false;
      for(const s of result.services){
        const provider=s.provider;
        const card=U.card(labels[provider],help[provider]);
        const row=U.row(s.configured?'已保存授权':'未连接',s.last?'上次验证 · '+U.stamp(s.last):'尚无成功检查记录');
        if(states[s.status])row.main.append(U.node('p',states[s.status],s.status==='failed'?'error-message':'muted'));
        const run=async(action,details={})=>{
          clearTimeout(timer);
          try{
            const info=await post({provider,action,...details});
            if(!live())return;
            if(info.link){
              links.set(provider,info.link);
              window.location.href=info.link;
            }
          }finally{if(live())await refresh();}
        };
        if(s.expires){
          pending=true;
          row.main.append(U.node('p','有效至 '+U.stamp(s.expires),'muted'));
          if(s.own && s.status==='waiting' && links.has(provider)){
            row.actions.append(U.button('再次唤起助手',()=>{window.location.href=links.get(provider);}));
          }
          if(s.own && s.status!=='checking')row.actions.append(U.button('取消',()=>run('cancel',{stamp:s.stamp})));
        }else{
          links.delete(provider);
          row.actions.append(U.button('在本机登录',()=>run('login'),{primary:true}));
          if(s.configured){
            row.actions.append(U.button('检查连接',()=>run('check',{revision:s.revision,confirmed:true})));
            row.actions.append(U.button('断开授权',()=>{
              if(confirm('确认断开 '+labels[provider]+'？依赖该授权的功能将无法继续。'))return run('disconnect',{revision:s.revision,confirmed:true});
            },{danger:true}));
          }
        }
        card.append(row.element);fragment.append(card);
      }
      cards.replaceChildren(fragment);
      if(pending)timer=setTimeout(()=>{if(live())refresh().catch(e=>U.notice(e.message,true));},2500);
    }
    intro.append(U.button('刷新账号状态',refresh));
    await refresh();
  }
  return {render};
})();
