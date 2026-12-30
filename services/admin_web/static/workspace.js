"use strict";
window.KurisuUI=(()=>{
  const el=id=>document.getElementById(id);
  const node=(tag,value,cls)=>{const n=document.createElement(tag);if(value!==undefined)n.textContent=value;if(cls)n.className=cls;return n;};
  const state={generation:0,route:null,directory:null,group:null,global:null,oldHash:'',lastGroup:'',timers:new Set(),busy:new Set(),refreshing:new Set()};
  const globalTabs=[['connections','账号连接'],['devices','登录设备'],['agent','个人助手'],['projects','项目工作区'],['reasoning','推理分级'],['quality','质量与反馈'],['private-memory','私人记忆'],['documents','私人知识库'],['briefing','个人早报'],['mail','邮件中心'],['gemini','Gemini 邮件转发'],['settings','全局功能'],['runtime','运行分析'],['vision','图片理解'],['models','模型与私聊'],['reminders','私人提醒'],['tasks','主人下载任务'],['tools','查询工具'],['daily','日报与公告'],['stickers','共享表情库'],['accounts','校园跑账户'],['blacklist','全局黑名单'],['activity','操作记录'],['status','运行状态']];
  const groupTabs=[['settings','聊天与配图'],['reasoning','推理分级'],['members','成员与画像'],['memories','三层记忆'],['interaction','互动与反馈'],['quiz','竞猜中心'],['runtime','运行分析'],['subscriptions','订阅与推送'],['tasks','本群任务'],['stickers','本群表情']];
  const stamp=value=>value?new Date(value*1000).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false}):'尚未读取';
  const api=async(path,body)=>(await request('/api/workspace/'+path,body===undefined?{}:{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})).json();
  function notice(text,error=false){showMessage(error?'workspace-error':'workspace-notice',text);if(error)showMessage('workspace-notice','');}
  function live(token){return authenticated&&token===state.generation;}
  function button(label,callback,{danger=false,primary=false,disabled=false}={}){const b=node('button',label,'button '+(primary?'button-primary':'button-quiet')+(danger?' button-danger':''));b.type='button';b.disabled=disabled;b.onclick=()=>guard(b,callback);return b;}
  async function guard(b,callback){const previous=b.textContent;b.disabled=true;try{await callback(b);}catch(e){if(authenticated)notice(e.message,true);}finally{if(b.isConnected){b.disabled=false;b.textContent=previous;}}}
  function link(label,hash,cls='button button-quiet'){const a=node('a',label,cls);a.href=hash;return a;}
  function card(title,note=''){const n=node('section',undefined,'workspace-card');if(title)n.append(node('h2',title));if(note)n.append(node('p',note,'muted'));return n;}
  function badge(label,on=false,warn=false){return node('span',label,'status-tag'+(on?' on':'')+(warn?' warn':''));}
  function empty(container,text){container.append(node('div',text,'workspace-empty'));}
  function row(title,detail=''){const r=node('article',undefined,'entity-row'),main=node('div',undefined,'entity-main'),actions=node('div',undefined,'entity-actions');main.append(node('h3',title));if(detail)main.append(node('p',detail));r.append(main,actions);return {element:r,main,actions};}
  function field(form,label,name,value='',type='text'){const wrap=node('label',label),input=node(type==='textarea'?'textarea':'input',undefined,'workspace-input');input.name=name;if(type!=='textarea')input.type=type;input.value=value;wrap.append(input);form.append(wrap);return input;}
  function select(form,label,name,options,value=''){const wrap=node('label',label),input=node('select',undefined,'workspace-select');input.name=name;input.setAttribute('aria-label',label);for(const [id,title] of options){const o=node('option',title);o.value=id;input.append(o);}input.value=options.some(([id])=>id===value)?value:(options[0]?.[0]||'');wrap.append(input);form.append(wrap);return input;}
  function toggle(label,checked,onChange,note=''){const wrap=node('div',undefined,'setting-row'),head=node('div',undefined,'setting-heading'),b=node('button',checked?'已开启':'已关闭','switch-button');b.type='button';b.role='switch';b.setAttribute('aria-label',label);b.setAttribute('aria-checked',String(checked));head.append(node('strong',label),b);wrap.append(head);if(note)wrap.append(node('p',note));b.onclick=()=>guard(b,async()=>{b.textContent='正在保存';await onChange(!checked);});return wrap;}
  function segments(label,options,value,onChange,note=''){const wrap=node('div',undefined,'setting-row');wrap.append(node('strong',label));if(note)wrap.append(node('p',note));const buttons=node('div',undefined,'segmented');for(const [id,title] of options){const b=node('button',title);b.type='button';b.setAttribute('aria-pressed',String(value===id));b.onclick=async()=>{for(const child of buttons.children)child.disabled=true;try{await onChange(id);}catch(e){if(authenticated)notice(e.message,true);}finally{for(const child of buttons.children)child.disabled=false;}};buttons.append(b);}wrap.append(buttons);return wrap;}
  function stepper(label,value,limits,onChange){const wrap=node('div',undefined,'setting-row');wrap.append(node('strong',label));const controls=node('div',undefined,'stepper'),range=node('input'),out=node('output',value+' 秒');range.type='range';range.min=limits[0];range.max=limits[1];range.value=value;range.setAttribute('aria-label',label);let draft=value;range.oninput=()=>{draft=Number(range.value);out.textContent=draft+' 秒（待保存）';};controls.append(range,out,button('减少',()=>{draft=Math.max(limits[0],draft-1);range.value=draft;out.textContent=draft+' 秒（待保存）';}),button('增加',()=>{draft=Math.min(limits[1],draft+1);range.value=draft;out.textContent=draft+' 秒（待保存）';}),button('应用',()=>onChange(draft),{primary:true}));for(const n of [8,15,30,60].filter(n=>n>=limits[0]&&n<=limits[1]))controls.append(button(n+' 秒',()=>onChange(n)));wrap.append(controls);return wrap;}
  async function job(action,params,{confirm='',label='',refresh=true}={}){
    if(confirm&&!window.confirm(confirm))return null;
    const routeHash=location.hash,key=action+JSON.stringify(params),scopeLabel=state.group?.group?.name||'全局';
    if(state.busy.has(key))return null;state.busy.add(key);
    try{notice((label||'操作')+'正在处理…');showMessage('workspace-error','');
      const first=await (await request('/api/management/jobs',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id:crypto.randomUUID(),action,params,confirmed:Boolean(confirm)})})).json();
      let result=first;
      for(let attempt=0;['queued','running'].includes(result.state)&&attempt<300;attempt++){
        await new Promise(resolve=>setTimeout(resolve,800));if(!authenticated)throw new Error('登录已过期。');
        result=await (await request('/api/management/jobs/'+first.id)).json();
      }
      if(['queued','running'].includes(result.state)){notice(scopeLabel+'：操作仍在后台处理，可在全局操作记录中查看。');return result;}
      if(result.state!=='done')throw Object.assign(new Error(result.result||'操作未完成。'),{status:result.data?.status,state:result.state});
      if(authenticated&&location.hash===routeHash){notice(result.result||'已保存。');if(refresh){state.directory=null;await render();}}else if(authenticated)notice(scopeLabel+'：'+(result.result||'操作已完成。'));
      return result;
    }catch(e){if(authenticated)notice(scopeLabel+'：'+e.message,true);throw e;}finally{state.busy.delete(key);}
  }
  function dialog(title){const d=node('dialog',undefined,'workspace-dialog'),header=node('header'),body=node('div'),footer=node('footer'),error=node('p','','error-message');header.append(node('h2',title),button('关闭',()=>d.close()));d.append(header,body,error,footer);document.body.append(d);d.addEventListener('close',()=>d.remove());d.showModal();return {element:d,body,footer,error};}
  function parse(){
    let parts=location.hash.slice(1).split('/');
    if(parts[0]===''||parts[0]==='home')return {kind:'home',tab:''};
    if(parts[0]==='functions')parts=['groups'];
    if(parts[0]==='overview')parts=['global','status'];
    if(parts[0]==='stickers')parts=['global','stickers'];
    if(parts[0]==='profiles')parts=state.lastGroup?['group',state.lastGroup,'members']:['groups'];
    if(parts[0]==='group'&&/^[1-9][0-9]{0,18}$/.test(parts[1]||'')){
      const tab=parts[2]==='member'||groupTabs.some(t=>t[0]===parts[2])?parts[2]:'settings';
      return {kind:'group',group:parts[1],tab,member:parts[3]};
    }
    if(parts[0]==='groups'&&parts[1]==='relay'){
      const page=window.KurisuRelay.pages.some(([key])=>key===parts[2])?parts[2]:'';
      return {kind:'relay',page};
    }
    if(parts[0]==='global'){
      return {kind:'global',page:parts[2],item:parts[3],tab:globalTabs.some(t=>t[0]===parts[1])?parts[1]:'settings'};
    }
    return {kind:'groups',tab:''};
  }
  function park(){const bank=el('workspace-components');for(const id of ['console-accounts','console-overview','console-profiles']){const n=el(id);if(n){n.hidden=true;bank.append(n);}}}
  function mountExisting(id){const n=el(id);n.hidden=false;el('workspace-content').append(n);return n;}
  async function render(){
    if(!authenticated)return;
    const token=++state.generation, route=parse(), shell=window.KurisuShell, target=el('workspace-content');
    state.route=route;state.group=null;state.global=null;park();
    window.KurisuQuiz?.clear();window.KurisuStickers?.clear();window.KurisuProfiles?.clear();
    target.replaceChildren(node('p','正在读取当前状态…','directory-state'));
    el('workspace-heading').replaceChildren();
    shell.navigation(route);
    try{
      await window.KurisuSections.load(route);
      if(!live(token))return;
      if(route.kind==='home'){
        await shell.home(token);
      }else if(route.kind==='relay'){
        await window.KurisuRelay.render(target,route.page,token);
      }else if(route.kind==='groups'||route.kind==='group'){
        if(!state.directory){
          const groups=await api('groups');
          if(!live(token))return;
          state.directory=groups;
        }
        if(route.kind==='groups')landing(token);
        else{
          shell.groupPicker(route);
          const data=await api('groups/'+route.group);
          if(!live(token))return;
          state.group=data;state.lastGroup=route.group;
          heading(data.group.name,'本群 · '+data.group.id,
            button('切换群',()=>shell.search(true)),button('刷新群状态',()=>reload(true)));
          await window.KurisuGroupWorkspace.render(data,route,token);
        }
      }else{
        const title=globalTabs.find(t=>t[0]===route.tab)[1];
        const page=route.tab==='agent'?(Object.hasOwn(window.KurisuSections.links,route.page)?window.KurisuSections.links[route.page]:window.KurisuSections.links.home):title;
        heading(page,'');
        if(['tasks','stickers','tools','daily','blacklist','activity','vision'].includes(route.tab)&&!state.directory){
          const groups=await api('groups');
          if(!live(token))return;
          state.directory=groups;
        }
        const data=['settings','models','daily','blacklist','accounts'].includes(route.tab)?await api('global'):{};
        if(!live(token))return;
        state.global=data;
        await window.KurisuGlobalWorkspace.render(data,route,token);
      }
      if(live(token))state.oldHash=location.hash;
    }catch(e){
      if(live(token)){
        target.replaceChildren(button('重新读取',render));
        notice(e.message,true);
      }
    }
  }
  function heading(title,subtitle,...actions){
    const h=el('workspace-heading'),copy=node('div');
    copy.append(node('h1',title));
    if(subtitle)copy.append(node('p',subtitle));
    h.replaceChildren(copy,...actions);
    document.title=title+' · Kurisu';
  }
  function landing(token){
    heading('群管理','按群设置聊天、成员和订阅',button('刷新群目录',()=>refreshDirectory('groups',null,true)));
    const content=el('workspace-content');content.replaceChildren();const data=state.directory;
    const search=node('input',undefined,'workspace-input');
    search.type='search';search.placeholder='搜索群名或群号';search.setAttribute('aria-label',search.placeholder);
    const count=node('span'),bar=node('div',undefined,'group-finder');
    count.setAttribute('role','status');
    bar.append(search,count);
    content.append(bar,node('p',data.error||((data.stale?'当前显示已保存的目录。':'群目录已更新。')+' 最近读取 · '+stamp(data.at)),'directory-state'));
    const grid=node('div',undefined,'workspace-grid');
    for(const item of data.items){
      const c=card('');c.classList.add('group-card');c.dataset.id=item.id;
      c.dataset.search=(item.name+' '+item.id).toLowerCase();
      const top=node('div',undefined,'group-summary');
      top.append(node('h2',item.name),badge(item.allowed?'已授权':'未授权',item.allowed));
      c.append(top,node('p',(item.member_count==null?'成员数量待更新':item.member_count+' 位成员')+' · '+item.id,'muted'));
      if(item.allowed)c.append(node('p',(item.autoreply?'接话已开':'接话已关')+' · '+(item.backend==='gpt'?'GPT':'DeepSeek'),'muted'));
      c.append(link('管理这个群','#group/'+item.id+'/settings','button button-primary'));
      if(item.allowed)c.append(link('订阅管理','#group/'+item.id+'/subscriptions'),link('竞猜中心','#group/'+item.id+'/quiz'));
      grid.append(c);
    }
    const none=node('div',data.items.length?'没有匹配的群，请检查群名或群号。':'暂时没有群目录，请在机器人在线时刷新。','workspace-empty');
    content.append(grid,none);
    search.oninput=()=>{
      let found=0;
      for(const c of grid.children){
        c.hidden=!c.dataset.search.includes(search.value.trim().toLowerCase());
        if(!c.hidden)found++;
      }
      count.textContent=found+' 个群';none.hidden=found>0;
    };
    search.oninput();
    if(data.stale&&Date.now()/1000-(data.attempted_at||0)>30)quietRefresh('groups',null,token);
  }
  async function refreshDirectory(kind,group,force=false){const routeHash=location.hash;const params={kind,force};if(group)params.group=group;const result=await job('ui.refresh',params,{label:'刷新目录',refresh:false});if(result?.state==='done'&&authenticated&&location.hash===routeHash){state.directory=null;await render();}return result;}
  function quietRefresh(kind,group,token){const key=kind+':'+(group||'');if(state.refreshing.has(key))return;state.refreshing.add(key);const params={kind};if(group)params.group=group;job('ui.refresh',params,{label:'更新目录',refresh:false}).then(async()=>{if(live(token)){state.directory=null;await render();}}).catch(()=>{}).finally(()=>state.refreshing.delete(key));}
  async function reload(directory=false){if(directory)state.directory=null;await render();}
  async function navigate(){if(!authenticated)return;if(state.oldHash&&location.hash!==state.oldHash){if(window.KurisuProfiles?.canLeave&&!window.KurisuProfiles.canLeave()){history.replaceState(null,'',state.oldHash);return;}if(window.KurisuStickers?.canLeave&&!window.KurisuStickers.canLeave()){history.replaceState(null,'',state.oldHash);return;}}document.querySelectorAll('dialog.workspace-dialog[open]').forEach(d=>d.close());showMessage('workspace-notice','');showMessage('workspace-error','');await render();window.scrollTo({top:0});}
  function clear(){document.title='Kurisu · QQ 管理';state.generation++;state.lastGroup='';state.route=null;state.directory=null;state.group=null;state.global=null;state.oldHash='';state.busy.clear();state.refreshing.clear();for(const timer of state.timers)clearTimeout(timer);state.timers.clear();park();window.KurisuQuiz?.clear();window.KurisuStickers?.clear();for(const id of ['workspace-sidebar','workspace-heading','workspace-tabs','workspace-content'])el(id)?.replaceChildren();showMessage('workspace-error','');showMessage('workspace-notice','');document.querySelectorAll('.workspace-dialog').forEach(d=>d.remove());}
  window.addEventListener('hashchange',navigate);
  return {el,node,api,state,live,globalTabs,groupTabs,heading,notice,button,link,card,badge,row,field,select,toggle,segments,stepper,job,dialog,stamp,empty,render,reload,refreshDirectory,quietRefresh,mountExisting,clear,activate:navigate};
})();
window.KurisuConsole=window.KurisuUI;
