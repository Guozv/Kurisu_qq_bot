"use strict";
window.KurisuSites=(()=>{
  const U=window.KurisuUI;
  const labels={notice:'教务通知',timetable:'个人课表',exam:'考试安排',grade:'成绩',credit:'学分'};
  const allTargets=Object.keys(labels);
  const names={active:'已授权',expired:'需要重新扫码',revoked:'已停止读取，待删除会话'};
  const retention='仅在本地留档已核验范围内的个人课表、考试安排和学分。课表只能查看已保存的日期。成绩和教务通知不留档。';
  const savedNotice=result=>result.archived===true?'已更新本地留档。':result.archived===false?'本次未能更新留档，已有留档不受影响。':'';
  const api=async body=>body ? (await request('/api/workspace/agent/sites',{
    method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body),timeoutMs:50000
  })).json() : U.api('agent/sites');

  async function render(root,live){
    let revision=0;
    function details(title){
      const d=U.dialog(title);
      const close=()=>d.element.close();
      const timer=setTimeout(close,60000);
      window.addEventListener('pagehide',close);
      d.element.addEventListener('close',()=>{
        clearTimeout(timer);
        window.removeEventListener('pagehide',close);
        d.body.replaceChildren();
      },{once:true});
      return d;
    }
    function viewArchive(a,title){
      const d=details(title+' · 本地留档');
      const note=a.status==='expired'?'HUB 登录已过期，留档可能已过时。请重新扫码核对最新信息。':'留档反映读取时的内容。可通过只读检查核对最新信息。';
      d.body.append(U.node('p',note+'详情将在 60 秒后关闭。','muted'));
      if(a.targets[0]==='timetable'){
        const dates=U.select(d.body,'课表日期','day',a.archive.map(item=>[item.day,item.day]));
        dates.onchange=()=>load(dates.value);
      }
      const content=U.node('div');
      content.setAttribute('role','status');
      d.body.append(content);
      let requestId=0;
      async function load(day){
        const id=++requestId;
        const current=()=>live()&&d.element.open&&id===requestId;
        content.textContent='正在读取本地留档…';
        try{
          const saved=await api({action:'archive',account:a.account,day});
          if(!current())return;
          content.replaceChildren(U.node('p','留档时间 '+U.stamp(saved.at),'muted'));
          for(const line of saved.rows)content.append(U.node('p',line));
        }catch(e){
          if(current())content.textContent=e.message;
        }
      }
      load(a.archive[0].day);
    }
    async function refresh(){
      const seq=++revision;
      const info=await api();
      if(!live()||revision!==seq)return;
      const head=U.card('华中科技大学 · HUB','使用企业微信扫码一次，分别验证教务通知、个人课表、考试安排、成绩和学分。');
      const bar=U.node('div',undefined,'control-actions');
      bar.append(U.button('扫码登录',()=>start(null),{primary:true,disabled:!info.available}),U.button('刷新状态',refresh));
      if(info.accounts.some(a=>a.status==='active')&&!info.accounts.some(a=>a.status==='active'&&a.targets.includes('exam'))){
        bar.append(U.button('仅补授权考试安排',()=>start(null,['exam']),{disabled:!info.available}));
      }
      head.append(bar);
      if(!info.available)U.empty(head,'教务读取服务尚未连接，请稍后刷新。');
      head.append(U.node('p','仅查询，不提交修改。主人私聊按需查询时，GPT 可读取已授权栏目的必要脱敏内容，包括成绩与学分明细。不会向模型提供登录凭据。','muted'));
      const list=U.card('已授权栏目','可逐项检查和撤销。同一账号、相同栏目与范围验证通过后，恢复因登录过期暂停的周期巡查。');
      list.append(U.node('p',retention+'HUB 登录过期后仍可查看留档，内容可能已过时。撤销授权时删除对应留档。','muted'));
      if(!info.accounts.length)U.empty(list,'暂无授权。扫码后可在巡查中心添加规则。');
      for(const a of info.accounts){
        const title=labels[a.targets[0]]+' · '+a.account.slice(-5);
        const row=U.row(title,names[a.status]+' · 最近读取 '+U.stamp(a.last_read));
        if(a.archive){
          const latest=a.archive[0];
          const summary=latest?'最新留档 '+U.stamp(latest.at)+' · '+latest.count+' 条'+(latest.day?' · 课表日期 '+latest.day:''):'暂无本地留档';
          row.main.append(U.node('p',summary));
          if(latest)row.actions.append(U.button('查看留档',()=>viewArchive(a,title)));
        }
        if(a.status==='active'){
          row.actions.append(U.button('只读检查',async()=>{
            let result;
            try{result=await api({action:'check',account:a.account});}
            finally{await refresh();}
            if(!live())return;
            const d=details(title);
            d.body.append(U.node('p','本次读取 '+result.count+' 条。'+savedNotice(result)+'关闭后清除当前显示。'));
            for(const line of result.rows)d.body.append(U.node('p',line));
          },{disabled:!info.available}));
        }
        if(a.status!=='revoked')row.actions.append(U.button('重新扫码',()=>start(a.account),{disabled:!info.available}));
        row.actions.append(U.button('撤销并删除',async()=>{
          if(!confirm('停止「'+title+'」的读取并删除对应会话'+(a.archive?.length?'和本地留档':'')+'？关联任务将不能继续读取。'))return;
          try{await api({action:'revoke',account:a.account});}finally{await refresh();}
        },{danger:true}));
        list.append(row.element);
      }
      root.replaceChildren(head,list);
    }

    async function start(prior,targets=allTargets){
      const d=U.dialog('HUB · 企业微信扫码');
      const note=U.node('p',targets.length===1?'仅验证考试安排。扫码后通过学校统一认证进入移动考试系统，不会重验或替换其他栏目。':'扫码后逐项检查以下五个只读栏目，只保存验证通过的栏目。学校首页未提供的入口可跳过。');
      const phase=U.node('p','请确认授权范围。','hub-phase');
      phase.setAttribute('role','status');
      const box=U.node('div',undefined,'hub-code');
      const items=U.node('div',undefined,'hub-fields');
      const lines={};
      for(const target of targets){
        const line=U.node('div',undefined,'hub-field');
        line.append(U.node('span',labels[target]));
        lines[target]=U.node('div','尚未验证','muted');
        line.append(lines[target]); items.append(line);
      }
      d.body.append(note,U.node('p',targets.length===1?'本次仅在本地留档已核验的考试安排。':retention,'muted'),phase,box,items,U.node('p',
        '仅使用学校统一认证（pass.hust.edu.cn）。无需在管理页输入密码或验证码。授权后，主人私聊按需查询时，已授权栏目的必要脱敏内容（含成绩和学分明细）可交给 GPT，不交给其他模型。登录窗口最长开放 10 分钟。','muted'));
      let flow='',timer,deadline,checking=false,closed=false,attempt=0;
      const ready=new Set();
      const active=()=>!closed&&live()&&d.element.open;
      function erase(){
        box.querySelector('img')?.removeAttribute('src');
        box.replaceChildren();
      }
      const shutdown=()=>{if(d.element.open)d.element.close();};
      const end=()=>{
        if(closed)return;
        closed=true;
        clearTimeout(timer);clearTimeout(deadline);
        erase();
        window.removeEventListener('hashchange',shutdown);
        window.removeEventListener('pagehide',shutdown);
        if(flow)api({action:'close',flow}).catch(()=>{});
        if(live())refresh().catch(()=>{});
      };
      window.addEventListener('hashchange',shutdown);
      window.addEventListener('pagehide',shutdown);
      d.element.addEventListener('close',end,{once:true});

      function controls(label,onClick){
        d.footer.replaceChildren();
        if(label)d.footer.append(U.button(label,onClick,{primary:true}));
        d.footer.append(U.button(ready.size?'完成':'取消',shutdown));
      }
      function pending(){
        if(!active())return end();
        timer=setTimeout(poll,2000);
      }
      function failed(message){
        clearTimeout(timer);
        erase();
        phase.textContent=message;
        controls(flow?'刷新二维码':'重试',open);
      }
      function paint(result){
        if(!active())return end();
        d.error.textContent='';
        if(result.phase==='verified'){
          erase();
          return verify();
        }
        if(result.phase==='expired')return failed('二维码已过期，请刷新后重新扫码。');
        if(result.phase==='challenge')return failed('学校要求额外验证。请在学校官方页面处理后重试。');
        if(result.phase==='confirm'){
          erase();
          phase.textContent='等待手机确认或学校跳转。';
        }else{
          const src='data:image/png;base64,'+result.qr;
          if(box.firstChild?.src!==src){
            erase();
            const img=U.node('img');
            img.alt='华中科技大学统一身份认证二维码';
            img.src=src;
            box.append(img);
          }
          phase.textContent='请用企业微信扫描二维码，在手机上确认登录 HUB。';
        }
        controls('刷新二维码',open);
        pending();
      }
      async function open(){
        clearTimeout(timer);clearTimeout(deadline);
        const nonce=++attempt;
        erase();
        phase.textContent='正在连接学校统一身份认证…';
        controls();
        try{
          const result=await api({...(flow?{action:'refresh',flow}:{action:'start'}),approved:true,targets});
          if(!active()||nonce!==attempt){
            api({action:'close',flow:result.flow}).catch(()=>{});
            return;
          }
          flow=result.flow;
          deadline=setTimeout(()=>{
            if(!active())return end();
            attempt++;
            clearTimeout(timer);erase();
            if(flow)api({action:'close',flow}).catch(()=>{});
            flow='';
            phase.textContent='登录已超时，请关闭后重新扫码。';
            controls();
          },600000);
          await paint(result);
        }catch(e){
          if(active()&&nonce===attempt)failed(e.message);
        }
      }
      async function poll(){
        if(!active())return end();
        const nonce=attempt;
        try{
          const result=await api({action:'poll',flow});
          if(active()&&nonce===attempt)await paint(result);
        }catch(e){
          if(active()&&nonce===attempt)failed(e.message);
        }
      }
      async function verify(only){
        if(checking)return;
        const nonce=attempt;
        checking=true;
        clearTimeout(timer);
        controls();
        try{
          for(const target of targets){
            if(ready.has(target)||(only&&only!==target))continue;
            if(!active()||attempt!==nonce)return;
            phase.textContent='扫码成功，正在检查'+labels[target]+'…';
            lines[target].textContent='验证中';
            try{
              const r=await api({action:'verify',flow,target,prior});
              if(!active()||nonce!==attempt)return;
              const outcome=r.renewed?'已续期':'已授权';
              const msg=outcome+' · '+r.count+' 条'+(r.resumed?' · 已恢复 '+r.resumed+' 条巡查':'');
              lines[target].replaceChildren(U.badge(msg,true));
              if(savedNotice(r))lines[target].append(U.node('p',savedNotice(r),'muted'));
              if(r.needs_review)lines[target].append(U.node('p','账号或范围无法与旧授权对应，原巡查需手动核对。','muted'));
              ready.add(target);
            }catch(e){
              if(!active()||nonce!==attempt)return;
              lines[target].textContent=e.message;
            }
          }
          if(!active()||nonce!==attempt)return;
          phase.textContent='已验证 '+ready.size+' / '+targets.length+' 个栏目。'+(ready.size===targets.length?'':ready.size?'已通过的栏目可直接使用。':'已完成扫码，尚未保存可用栏目。');
          if(ready.size===targets.length){
            clearTimeout(deadline);
            api({action:'close',flow}).catch(()=>{});
            flow='';
            controls();
          }else{
            controls('重试未通过的栏目',()=>verify());
            for(const target of targets){
              if(!ready.has(target)&&!lines[target].querySelector('button')){
                const retry=U.button('仅重试'+labels[target],()=>verify(target));
                lines[target].append(retry);
              }
            }
          }
        }finally{checking=false;}
      }
      controls('确认授权并获取二维码',open);
    }
    await refresh();
  }
  return {render};
})();
