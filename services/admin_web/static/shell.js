"use strict";
window.KurisuShell=(()=>{
  const U=window.KurisuUI;
  const {el,node,link,card,live,state,api,stamp}=U;
  const sections={
    agent:['projects','documents','private-memory','reminders','briefing','mail','gemini','quality'],
    connections:['connections','accounts'],
    system:['settings','models','reasoning','tools','daily','tasks','stickers','blacklist','status','runtime','vision','activity','devices']
  };
  const aliases={
    vision:'看图 视觉 图片诊断 缓存',stickers:'表情包 贴图',settings:'全局开关',models:'GPT Qwen 千问 DeepSeek 混合 分流',
    sites:'HUB 华中大 教务 成绩 课表',mail:'Gmail 邮箱',subscriptions:'推送 Steam HLTV Tibo 日报',
    inventory:'统一任务 研究 监控 巡查 目标 DDL 下载',reminders:'DDL 日程',connections:'账号登录 微信 Pixiv ChatGPT',patrol:'定时 监控 预演 巡检',goals:'长期目标 动态巡查 截止时间',events:'证据 核验 提醒草稿',
    notifications:'投递 回执 重发',network:'网络状态 专线',groups:'消息 管理 群友'
  };
  const symbols={
    home:'M3 10 12 3l9 7v10a1 1 0 0 1-1 1h-5v-8H9v8H4a1 1 0 0 1-1-1Z',
    groups:'M15 8a4 4 0 1 1-8 0 4 4 0 0 1 8 0ZM3 21v-2c0-6 15-6 15 0v2M18 4q6 4 0 8m2 3q3 2 2 6',
    agent:'M4 5h16a1 1 0 0 1 1 1v11H9l-5 4V5Zm4 6h.1m4 0h.1m4 0h.1',
    connections:'M14 7l2-2a4 4 0 0 1 6 6l-4 4q-3 3-6 0M10 17l-2 2a4 4 0 0 1-6-6l4-4q3-3 6 0m-4 7 8-8',
    system:'M3 6h7m4 0h7M3 12h11m4 0h3M3 18h3m4 0h11M10 4v4m8 2v4m-12 2v4',
    search:'M17 10a7 7 0 1 1-14 0 7 7 0 0 1 14 0Zm-2 5 6 6',
    next:'m10 6 6 6-6 6',fold:'M4 4h16v16H4ZM9 4v16m7-11-3 3 3 3',
    health:'M2 13h5l3-8 4 14 3-6h5',message:'M3 4h18v13H8l-5 4V4Zm5 5h8m-8 4h5',
    clock:'M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0ZM12 6v6l4 2',
    memory:'M4 4h16v16H4ZM9 4v16m3-11h5m-5 4h3',shield:'M12 2l8 4v6q0 6-8 10-8-4-8-10V6ZM8 12l3 3 5-6',
    grid:'M4 4h6v6H4ZM14 4h6v6h-6ZM4 14h6v6H4ZM14 14h6v6h-6Z'
  };
  function icon(name){
    const ns='http://www.w3.org/2000/svg',i=document.createElementNS(ns,'svg'),p=document.createElementNS(ns,'path');
    i.setAttribute('aria-hidden','true');i.setAttribute('viewBox','0 0 24 24');i.classList.add('shell-icon');
    p.setAttribute('d',symbols[name]);i.append(p);return i;
  }
  const destination=job=>'#global/agent/'+(job.kind==='patrol'?'patrol':'jobs')+'/'+encodeURIComponent(job.id);
  const title=k=>U.globalTabs.find(t=>t[0]===k)?.[1]||k;
  function areaOf(route){
    if(route.kind==='home')return 'home';
    if(route.kind!=='global')return 'groups';
    if(route.tab==='agent')return route.page==='sites'?'connections':'agent';
    return Object.keys(sections).find(k=>sections[k].includes(route.tab))||'system';
  }
  function navigation(route){
    const side=el('workspace-sidebar'),tabs=el('workspace-tabs'),area=areaOf(route);
    const rail=document.querySelector('.shell-rail');
    side.replaceChildren();tabs.replaceChildren();
    rail.append(tabs,side);
    tabs.setAttribute('aria-label','管理项目');
    tabs.className='workspace-tabs';
    document.querySelectorAll('[data-workspace-nav]').forEach(a=>{
      if(a.dataset.workspaceNav===area)a.setAttribute('aria-current','page');
      else a.removeAttribute('aria-current');
    });
    const add=(n,label,href,active)=>{
      const a=link(label,href,'');
      if(active)a.setAttribute('aria-current','page');
      n.append(a);
    };
    if(route.kind==='groups'||route.kind==='relay'){
      tabs.setAttribute('aria-label',route.kind==='groups'?'群管理栏目':'搬屎中心栏目');
      if(route.kind==='relay')tabs.classList.add('relay-tabs');
      add(tabs,'群目录','#groups',route.kind==='groups');
      if(route.kind==='groups')add(tabs,'搬屎中心','#groups/relay',false);
      else for(const [key,label] of window.KurisuRelay.pages){
        add(tabs,label,window.KurisuRelay.href(key),route.page===key);
      }
    }else if(route.kind==='group'){
      const active=route.tab==='member'?'members':route.tab;
      tabs.setAttribute('aria-label','群设置栏目');
      for(const [key,label] of U.groupTabs)add(tabs,label,'#group/'+route.group+'/'+key,key===active);
    }else if(route.kind==='global'){
      if(area==='agent'){
        tabs.setAttribute('aria-label','个人助手栏目');
        const here=route.tab==='agent'?(route.page||'home'):'';
        for(const [key,label] of Object.entries(window.KurisuSections.links)){
          if(key!=='sites')add(tabs,label,'#global/agent/'+key,here===key);
        }
      }
      if(area==='connections'){
        add(tabs,'账号总览','#global/connections',route.tab==='connections'&&route.page!=='xhs');
        add(tabs,'小红书','#global/connections/xhs',route.tab==='connections'&&route.page==='xhs');
        add(tabs,'网站与账号','#global/agent/sites',route.page==='sites');
        add(tabs,'QQ 登录','#global/status',false);
        add(tabs,'校园跑账户','#global/accounts',route.tab==='accounts');
      }else{
        for(const key of sections[area])add(tabs,title(key),'#global/'+key,route.tab===key);
      }
      const options=[...U.globalTabs];
      const chooser=U.select(side,'全局管理项目','global_page',options,route.tab);
      chooser.parentElement.className='shell-select';
      chooser.onchange=()=>{location.hash='#global/'+chooser.value;};
    }
    const active=tabs.querySelector('[aria-current]');
    if(active){
      tabs.scrollLeft=Math.max(0,active.offsetLeft-tabs.clientWidth/2);
      if(matchMedia('(min-width: 901px)').matches){
        const top=active.getBoundingClientRect().top;
        if(top>innerHeight-65 || top<70)rail.scrollTop+=top-150;
      }
    }else rail.scrollTop=0;
  }
  function groupPicker(route){
    const side=el('workspace-sidebar'),nav=node('nav',undefined,'workspace-menu shell-group-links');
    nav.setAttribute('aria-label','切换当前群');
    nav.append(node('small','切换群聊'));
    for(const g of state.directory.items){
      const a=link(g.name,'#group/'+g.id+'/settings','');
      a.append(node('small',g.id));
      if(g.id===route.group)a.setAttribute('aria-current','page');
      nav.append(a);
    }
    side.append(nav);
  }

  const labels={awaiting:'待确认',running:'执行中',done:'已完成',failed:'失败',paused:'已暂停',cancelled:'已取消',queued:'等待执行'};
  function status(data){
    const box=el('shell-qq');
    if(!box)return;
    const online=!!data?.ready;
    box.textContent=online?'在线':data?.status==='online'?'连接中':data?'检查连接':'待检测';
    box.dataset.tone=online?'ok':data?'warn':'';
  }
  function shortcut(label,href,name){
    const row=link(label,href,'shell-shortcut');
    row.prepend(icon(name));row.append(icon('next'));
    return row;
  }
  function connections(root){
    const c=card('登录与授权','选择需要检查的服务。');
    for(const v of [['QQ 登录与连接','#global/status','message'],['HUB 网站与账号','#global/agent/sites','shield'],
        ['Gmail 邮件中心','#global/mail','agent'],['ChatGPT 模型与私聊','#global/models','system'],
        ['校园跑账户','#global/accounts','health'],['校园跑个人管理','/sports/','next']])c.append(shortcut(...v));
    root.replaceChildren(c);
  }
  function metric(text,href,name,value,tone){
    const a=link('',href,'shell-metric');
    const head=node('span',text),b=node('strong',value);
    head.prepend(icon(name));b.dataset.tone=tone;
    if(name==='message')b.id='shell-qq';
    a.append(head,b);return a;
  }
  async function home(token){
    U.heading('首页','',U.button('刷新状态',()=>Promise.all([refreshStatus(),U.render()])));
    const data=await api('home');
    if(!live(token))return;
    const root=el('workspace-content'),board=node('div',undefined,'home-board');
    const stats=node('div',undefined,'home-metrics');
    const network={unknown:'待检测',paused:'已暂停',stale:'待复查',healthy:'正常',failed:'连接异常'};
    const local={off:'未开启',configured:'已配置',recent:'近期可用',paused:'部分暂停',failed:'需检查'};
    const tone=v=>['paused','failed','stale'].includes(v)?'warn':['healthy','recent'].includes(v)?'ok':'';
    stats.append(metric('QQ 连接','#global/status','message','待检测',''),
        metric('GPT 专线','#global/agent/network','health',network[data.network],tone(data.network)),
        metric('Qwen 分流','#global/models','system',local[data.local],tone(data.local)));
    const actions=card('常用操作');actions.classList.add('home-actions');
    for(const item of [['群聊设置','#groups','groups'],['新建巡查','#global/agent/patrol','clock'],
      ['三层记忆','#groups','memory'],['查看通知','#global/agent/notifications','message'],
      ['联网查询','#global/agent/query','search'],['连接账号','#global/connections','connections']]){
      const a=shortcut(...item);
      if(item[0]==='三层记忆')a.onclick=e=>{e.preventDefault();search(true,'memories');};
      actions.append(a);
    }
    const inbox=card('待处理'),alerts=[];
    for(const name of data.restarts||[])alerts.push(['近 1 小时有后台任务重启 · '+name,'查看状态','#global/status']);
    for(const name of data.background_errors||[])alerts.push(['后台任务执行异常 · '+name,'查看状态','#global/status']);
    if(!data.owner)alerts.push(['助手暂未连接','检查机器人状态','#global/status']);
    if(data.expired)alerts.push([data.expired+' 项 HUB 授权过期','重新授权','#global/agent/sites']);
    if(tone(data.network)==='warn')alerts.push(['GPT 专线'+network[data.network],'查看网络','#global/agent/network']);
    if(tone(data.local)==='warn')alerts.push(['Qwen 分流'+local[data.local],'查看配置','#global/models']);
    if(data.counts.awaiting)alerts.push([data.counts.awaiting+' 项任务等待确认','查看任务','#global/agent/pending']);
    if(data.issues)alerts.push([data.issues+' 条投递需要核对','核对回执','#global/agent/notifications']);
    for(const [name,action,href] of alerts){
      const row=U.row(name);
      row.actions.append(link(action,href));inbox.append(row.element);
    }
    if(!alerts.length){
      const clear=node('div',undefined,'all-clear');
      clear.append(icon('shield'),node('strong','暂无待处理事项'));
      inbox.append(clear);
    }
    const updates=card('最近任务');updates.classList.add('home-updates');
    updates.querySelector('h2').append(link('全部任务','#global/agent/inventory','control-link'));
    for(const job of data.jobs){
      const a=link('',destination(job),'recent-task'),txt=node('span');
      txt.append(node('strong',job.title),node('small',stamp(job.updated)+' · #'+job.id));
      a.append(txt,U.badge(labels[job.state]||'待核对',job.state==='done',['failed','paused'].includes(job.state)),icon('next'));
      updates.append(a);
    }
    if(!data.jobs.length)U.empty(updates,'还没有任务。新建巡查或向个人助手发送委托后，进展会显示在这里。');
    board.append(stats,inbox,actions,updates);
    root.replaceChildren(board);
    U.heading('首页','更新于 '+stamp(data.now)+' · 北京时间',U.button('刷新状态',()=>Promise.all([refreshStatus(),U.render()])));
    status(lastStatus);
  }

  function search(groupsOnly=false,target='settings'){
    if(!authenticated||document.querySelector('dialog[open]'))return;
    const d=U.dialog(groupsOnly?'选择群聊':'搜索与跳转');
    d.element.classList.add('jump-dialog');
    const input=node('input',undefined,'workspace-input');
    input.type='search';input.maxLength=80;input.autocomplete='off';
    input.placeholder=groupsOnly?'输入群名或群号':'输入功能名、群名、群号或任务编号';
    input.setAttribute('aria-label',input.placeholder);
    const results=node('div',undefined,'jump-list');
    d.body.append(input,results);input.focus();
    const items=[];
    const add=(name,href,section,alt='')=>items.push({name,href,section,words:[name,section,alt].join(' ').toLowerCase()});
    if(!groupsOnly){
      add('首页','#home','概览');
      add('群管理','#groups','群聊',aliases.groups);
      add('搬屎中心','#groups/relay','群管理','跨群转发 消息采集 素材库 AI 精选 盲测 投递记录');
      for(const [key,name] of U.globalTabs)add(name,'#global/'+key,'功能',aliases[key]);
      for(const [key,name] of Object.entries(window.KurisuSections.links))add(name,'#global/agent/'+key,'个人助手',aliases[key]);
      add('小红书','#global/connections/xhs','账号','XHS 小红书笔记 扫码');
      add('校园跑个人管理','/sports/','账号');
    }
    let timer,seq=0,groups=state.directory?.items,selection=-1,found=[];
    function draw(){
      const q=input.value.trim().toLowerCase();
      results.replaceChildren();selection=-1;
      const functionRows=items.filter(v=>v.words.includes(q));
      const groupRows=(groups||[]).filter(g=>(g.name+' '+g.id).toLowerCase().includes(q))
        .map(g=>({name:g.name,href:'#group/'+g.id+'/'+target,section:'群 · '+g.id}));
      const groupTabs=groupsOnly||!q?[]:U.groupTabs.filter(([k,v])=>(v+' '+(k==='settings'?'接话频率 自动接话 配图 复读':aliases[k]||'')).toLowerCase().includes(q));
      const scopes=groupTabs.map(([k,v])=>({name:v,section:'选择群聊',tab:k}));
      const tasks=found.map(j=>({name:j.title,section:'任务 · #'+j.id,href:destination(j)}));
      const rows=q?[...scopes,...tasks,...groupRows,...functionRows]:[...functionRows,...groupRows];
      for(const row of rows){
        const a= row.tab? U.button(row.name,()=>{d.element.close();search(true,row.tab);}):link(row.name,row.href,'');
        a.className='jump-result';a.append(node('small',row.section));
        a.onclick=row.tab?a.onclick:()=>d.element.close();
        results.append(a);
      }
      if(!rows.length)U.empty(results,groups?'未找到匹配的项目。':'正在读取群目录…');
    }
    input.oninput=()=>{
      clearTimeout(timer);const n=++seq,q=input.value.trim();
      found=[];draw();
      if(!groupsOnly&&q)timer=setTimeout(async()=>{
        try{
          const data=await api('find-tasks',{query:q});
          if(seq===n&&d.element.open){found=data.items;draw();}
        }catch{if(d.element.open)d.error.textContent='任务检索暂不可用，仍可查找功能和群。';}
      },240);
    };
    d.element.onkeydown=e=>{
      const links=[...results.querySelectorAll('.jump-result')];if(!links.length)return;
      if(e.key==='Enter'&&e.target===input){e.preventDefault();links[0].click();return;}
      if(!['ArrowDown','ArrowUp'].includes(e.key))return;
      e.preventDefault();
      const from=e.target===input&&e.key==='ArrowUp'?0:links.indexOf(e.target);
      selection=(from+(e.key==='ArrowUp'?-1:1)+links.length)%links.length;
      links[selection].focus();
    };
    d.element.addEventListener('close',()=>{clearTimeout(timer);seq++;},{once:true});
    draw();
    if(!groups)api('groups').then(x=>{if(d.element.open){groups=x.items;draw();}}).catch(()=>{
      if(d.element.open){groups=[];draw();d.error.textContent='群目录暂不可用。';}
    });
  }
  for(const a of document.querySelectorAll('[data-workspace-nav]')){
    const label=a.textContent;
    a.setAttribute('aria-label',label);a.title=label;
    a.replaceChildren(icon(a.dataset.workspaceNav),node('span',label));
  }
  const trigger=el('shell-search'),fold=el('shell-fold');
  trigger.prepend(icon('search'));trigger.onclick=()=>search();
  fold.append(icon('fold'),node('span','折叠导航'));
  fold.onclick=()=>{
    const folded=el('workspace').classList.toggle('folded');
    fold.setAttribute('aria-expanded',String(!folded));
    fold.setAttribute('aria-label',folded?'展开导航':'折叠导航');
  };
  document.addEventListener('keydown',event=>{
    if(authenticated&&(event.ctrlKey||event.metaKey)&&event.key.toLowerCase()==='k'){
      event.preventDefault();if(!event.repeat)search();
    }
  });
  return {navigation,groupPicker,home,connections,status,search};
})();
