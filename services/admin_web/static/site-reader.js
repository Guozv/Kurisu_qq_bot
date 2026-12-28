"use strict";
window.KurisuSites=(()=>{
  const U=window.KurisuUI;
  const labels={notice:'教务通知',timetable:'个人课表',exam:'考试安排',grade:'成绩',credit:'学分'};
  const names={active:'已授权',expired:'需要重新登录',revoked:'读取已停止，待删除会话'};
  const api=async body=>body ? (await request('/api/workspace/agent/sites',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body),timeoutMs:50000})).json() : U.api('agent/sites');
  async function render(root,live){
    let revision=0;
    async function refresh(){
      const seq=++revision;
      const info=await api();
      if(!live()||revision!==seq)return;
      const head=U.card('网站与账号','华中科技大学 · HUB。每次授权一个栏目，使用独立会话。仅查询，不自动选课或提交修改。');
      const form=U.node('div',undefined,'workspace-form');
      const target=U.select(form,'读取栏目','target',Object.entries(labels),'notice');
      form.append(U.button('打开登录窗口',()=>start(target.value),{primary:true,disabled:!info.available}));
      head.append(form,U.button('刷新状态',refresh));
      if(!info.available)U.empty(head,'独立浏览器尚未连接，请检查网站读取服务。');
      const list=U.card('已授权栏目','撤销会立即停止读取并删除服务器会话。重新登录会生成新的授权编号，请重新关联对应任务。');
      if(!info.accounts.length)U.empty(list,'暂无授权。完成登录后，打开目标栏目并验证，即可用于巡查。');
      for(const a of info.accounts){
        const title=labels[a.targets[0]]+' · '+a.account.slice(-5);
        const row=U.row(title,names[a.status]+' · 最近读取 '+U.stamp(a.last_read));
        if(a.status==='active'){
          row.actions.append(U.button('只读检查',async()=>{
            const result=await api({action:'check',account:a.account});
            if(!live())return;
            const d=U.dialog(title);
            d.body.append(U.node('p','本次读取 '+result.count+' 条。关闭后清除当前显示。'));
            for(const line of result.rows)d.body.append(U.node('p',line));
            const close=setTimeout(()=>d.element.close(),60000);
            d.element.addEventListener('close',()=>{clearTimeout(close);d.body.replaceChildren();});
            await refresh();
          },{disabled:!info.available}));
        }
        if(a.status!=='revoked')row.actions.append(U.button('重新登录',()=>start(a.targets[0],a.account),{disabled:!info.available}));
        row.actions.append(U.button('撤销并删除',async()=>{
          if(!confirm('停止此授权下的巡查并删除对应会话？'))return;
          try{await api({action:'revoke',account:a.account});}finally{await refresh();}
        },{danger:true}));
        list.append(row.element);
      }
      root.replaceChildren(head,list);
    }
    async function start(target,prior){
      const label=labels[target];
      const sensitive=target==='grade'||target==='credit';
      const extra=sensitive?'成绩、学分由本地程序核对，主动提醒不展示分数。':'必要的脱敏片段可发送给 GPT。';
      if(!confirm('打开独立浏览器并授权只读访问「'+label+'」？\n'+extra+'\n你将在服务器浏览器自行登录，验证通过后加密保存此栏目的登录状态。'))return;
      const d=U.dialog('HUB · '+label);
      const screen=U.node('img',undefined,'site-login-screen');
      screen.alt='正在连接服务器浏览器…';
      const status=U.node('p','仅在学校统一认证页面输入凭据。请确认地址。');
      d.body.append(status,screen,U.node('p','点击画面操作。请自行登录，打开「'+label+'」表格后验证。窗口 10 分钟后关闭，登录过期需本人重新操作。','muted'));
      const input=U.field(d.body,'向选中的输入框输入（仅统一身份认证页）','loginText','','password');
      input.autocomplete='off';
      const form=U.node('div',undefined,'entity-actions');
      d.body.append(form);
      let done=false,started=false,working=true,timer,queue=Promise.resolve(),pending=0;
      function paint(result){
        if(!live()||!d.element.open)return;
        status.textContent='当前学校域名 · '+result.origin;
        screen.src='data:image/jpeg;base64,'+result.frame;
        input.disabled=result.origin!=='pass.hust.edu.cn';
      }
      function interact(action,values={}){
        if(!live()||!d.element.open||working||done||pending>=8)return;
        pending++;
        queue=queue.then(async()=>{
          if(!live()||!d.element.open||done)return;
          if(action!=='screen')d.error.textContent='';
          const result=await api({action,...values});
          if(result.frame)paint(result);
        }).catch(e=>{d.error.textContent=e.message;}).finally(()=>{pending--;});
        return queue;
      }
      d.element.addEventListener('close',()=>{
        clearInterval(timer);
        input.value='';screen.removeAttribute('src');
        if(!done&&started)api({action:'close'}).catch(()=>{});
      });
      screen.onclick=e=>{
        if(!screen.naturalWidth)return;
        const rect=screen.getBoundingClientRect();
        interact('click',{x:Math.floor((e.clientX-rect.left)*screen.naturalWidth/rect.width),
                          y:Math.floor((e.clientY-rect.top)*screen.naturalHeight/rect.height)});
      };
      form.append(U.button('输入文字',async()=>{
        if(input.disabled||!input.value||working)return;
        const text=input.value;input.value='';
        await interact('type',{text});
      }));
      for(const key of ['Tab','Enter','Backspace','Control+A','Escape'])form.append(U.button(key,()=>interact('key',{key})));
      for(const [name,delta] of [['上滚',-450],['下滚',450]])form.append(U.button(name,()=>interact('wheel',{delta})));
      form.append(U.button('刷新画面',()=>interact('screen')));
      d.footer.append(U.button('验证并保存授权',async()=>{
        if(!started||working)return;
        if(!confirm('保存此页的「'+label+'」读取授权？\n'+extra+(prior?'\n成功后撤销旧授权。':'')))return;
        working=true;
        try{
          await queue;
          if(!live()||!d.element.open)return;
          const result=await api({action:'save',target,approved:true});
          done=true;d.element.close();
          if(prior)await api({action:'revoke',account:prior});
          U.notice('已验证 '+result.count+' 条记录。请在巡查任务中选择新授权。');
        }catch(e){if(done)U.notice('新授权已保存，旧会话删除失败，请单独撤销。',true);else d.error.textContent=e.message;}
        finally{working=false;await refresh();}
      },{primary:true}));
      try{
        const first=await api({action:'start',target,approved:true});
        started=true;
        if(!live()||!d.element.open){await api({action:'close'});return;}
        paint(first);
        working=false;
        const expires=Date.now()+600000;
        timer=setInterval(()=>{
          if(!live()||Date.now()>expires){d.element.close();return;}
          if(!document.hidden&&!pending)interact('screen');
        },1800);
      }catch(e){d.error.textContent=e.message;screen.alt='连接失败。请关闭窗口后重试。';}
    }
    await refresh();
  }
  return {render};
})();
