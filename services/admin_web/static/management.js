"use strict";
window.KurisuConsole = (() => {
  let catalog = null, category = "系统与权限", poll = null, generation = 0;
  const busy = new Set();
  const el = id => document.getElementById(id);
  const node = (tag, text, cls) => { const n=document.createElement(tag); if(text!==undefined)n.textContent=text; if(cls)n.className=cls; return n; };
  const api = async (path, body) => (await request('/api/management/'+path,body===undefined?{}:{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})).json();
  const stamp = value => value ? new Date(value*1000).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false}) : '';
  function error(message) { showMessage('management-error',message); }
  function chooseView() {
    const view=['overview','functions','profiles'].includes(location.hash.slice(1))?location.hash.slice(1):'overview';
    for(const name of ['overview','functions','profiles'])el('console-'+name).hidden=name!==view;
    document.querySelectorAll('[data-console-tab]').forEach(a=>{if(a.dataset.consoleTab===view)a.setAttribute('aria-current','page');else a.removeAttribute('aria-current');});
    if(!authenticated)return;
    if(view==='functions')refresh();
    if(view==='profiles')window.KurisuProfiles?.activate();
  }
  async function submit(action,params,button) {
    const key=action.id+JSON.stringify(params);
    if(busy.has(key))return;
    if(action.danger&&!window.confirm(action.label+'\n\n'+action.effect+'\n'+Object.entries(params).map(([k,v])=>((action.fields||[]).find(f=>f.name===k)?.label||k)+'：'+v).join('\n')+'\n\n确认执行？'))return;
    busy.add(key); if(button)button.disabled=true;
    try {
      error('');
      await api('jobs',{id:crypto.randomUUID(),action:action.id,params,confirmed:Boolean(action.danger)});
      if(!authenticated)return;
      await jobs();
      el('management-jobs').scrollIntoView({behavior:'smooth',block:'nearest'});
    } catch(e) {if(authenticated)error(e.message);}
    finally {busy.delete(key);if(button)button.disabled=false;}
  }
  function features() {
    el('management-features').replaceChildren();
    for(const feature of catalog.features){
      const b=node('button',undefined,'feature-toggle');b.type='button';b.setAttribute('aria-pressed',String(feature.enabled));
      b.append(node('strong',feature.label),node('span',feature.enabled?'已开启':'已关闭'));
      b.onclick=async()=>{b.disabled=true;await submit({id:'feature',label:feature.label,danger:false},{feature:feature.id,enabled:!feature.enabled},b);};
      el('management-features').append(b);
    }
  }
  function fieldInput(field,actionId) {
    const label=node('label',field.label);let input;
    if(field.type==='select'){
      input=node('select');for(const option of field.options){const o=node('option',option);o.value=option;input.append(o);}
    }else if(field.type==='group'&&actionId!=='group.add'){
      input=node('select');if(!field.required){const empty=node('option','不限定群（全局／主人／共享）');empty.value='';input.append(empty);}for(const gid of catalog.groups){const o=node('option',(catalog.group_names?.[gid]||'QQ群')+' · '+gid);o.value=gid;input.append(o);}
    }else if(field.type==='group'){
      input=node('input');input.type='text';input.inputMode='numeric';input.setAttribute('list','management-group-options');
    }else{input=node('input');input.type=['datetime-local','url'].includes(field.type)?field.type:'text';if(['id','integer'].includes(field.type))input.inputMode='numeric';}
    input.name=field.name;input.required=field.required;input.maxLength=1000;label.append(input);return label;
  }
  function actions() {
    if(!catalog)return;
    const query=el('management-search').value.trim().toLowerCase();
    el('management-categories').replaceChildren();
    const categories=[...new Set(catalog.actions.map(a=>a.category))];
    for(const item of categories){const b=node('button',item,'category-button');b.type='button';b.setAttribute('aria-pressed',String(category===item&&!query));b.onclick=()=>{category=item;el('management-search').value='';actions();};el('management-categories').append(b);}
    el('management-category-title').textContent=query?'搜索结果':category;
    const target=el('management-actions');target.replaceChildren();
    const list=catalog.actions.filter(a=>query?(a.label+' '+a.category).toLowerCase().includes(query):a.category===category);
    for(const action of list){
      const card=node('details',undefined,'action-card');card.append(node('summary',action.label),node('p',action.effect));
      const form=node('form',undefined,'control-form');for(const field of action.fields){if(action.id==='sticker.upload'&&field.name==='asset')continue;form.append(fieldInput(field,action.id));}
      if(action.id==='sticker.upload'){const label=node('label','图片（PNG、JPEG、GIF、WebP，最多 4 MiB）'),file=node('input');file.type='file';file.name='image';file.accept='image/png,image/jpeg,image/gif,image/webp';file.required=true;label.append(file);form.prepend(label);}
      const button=node('button',action.effect==='仅查询'?'查看':action.danger?'继续并确认':'执行','button '+(action.danger?'button-quiet':'button-primary'));button.type='submit';form.append(button);
      form.onsubmit=async event=>{event.preventDefault();const values=Object.fromEntries(new FormData(form).entries());if(action.id==='sticker.upload'){button.disabled=true;try{const file=values.image;if(file.size>4*1024*1024)throw new Error('图片不能超过 4 MiB。');const response=await request('/api/management/uploads',{method:'POST',headers:{'Content-Type':'application/octet-stream'},body:file});const upload=await response.json();delete values.image;values.asset=upload.id;await submit(action,values,button);}catch(e){if(authenticated)error(e.message);}finally{button.disabled=false;}}else submit(action,values,button);};
      card.append(form);target.append(card);
    }
    if(!list.length)target.append(node('p','没有匹配的操作。','empty-state'));
    if(category==='表情与工具'&&!query){const gallery=node('section',undefined,'sticker-gallery');gallery.append(node('h3','表情图片'));target.append(gallery);loadStickers(gallery);}
    if(category==='系统与权限'&&!query){const a=node('a','管理校园跑账户与访问授权 →','control-link');a.href='#overview';target.append(a);}
  }
  async function loadStickers(target){
    try{const data=await api('stickers');if(!authenticated||!target.isConnected)return;for(const item of data.items){const card=node('article',undefined,'sticker-tile'),img=node('img');img.src='/api/management/stickers/'+item.id+'/image';img.alt=item.name||'表情';img.loading='lazy';card.append(img,node('strong',item.name||'自动收藏'),node('small','#'+item.id+' · '+(item.mood||'未标记')+' · '+(item.shared?'共享':item.group_id?'群 '+item.group_id:'主人私聊')));const del=node('button','删除','button button-quiet');del.type='button';del.onclick=()=>submit(catalog.actions.find(a=>a.id==='sticker.delete'),{job:String(item.id),group:item.group_id},del);card.append(del);target.append(card);}if(!data.items.length)target.append(node('p','还没有可用的图片表情。','empty-state'));}catch(e){if(authenticated)error(e.message);}
  }
  async function jobs() {
    const mine=generation;
    try{
      const data=await api('jobs');if(!authenticated||mine!==generation)return;
      const target=el('management-jobs');target.replaceChildren();
      const labels={queued:'等待处理',running:'正在执行',done:'已处理',failed:'未完成',uncertain:'需核对结果',expired:'已过期'};
      for(const job of data.items){
        const item=node('article',undefined,'job-card'),header=node('div',undefined,'job-heading');
        const name=catalog?.actions.find(a=>a.id===job.action)?.label||(job.action==='feature'?'更新功能开关':job.action);
        header.append(node('strong',name),node('span',labels[job.state]||job.state,'job-state '+job.state));item.append(header,node('p',stamp(job.created_at)+' · 北京时间','control-count'));
        if(job.result)item.append(node('pre',job.result,'job-result'));
        target.append(item);
      }
      if(!data.items.length)target.append(node('p','暂时没有操作记录。','empty-state'));
      if(data.items.some(j=>['queued','running'].includes(j.state))){
        clearTimeout(poll);poll=setTimeout(async()=>{await jobs();if(authenticated&&catalog){const updated=await api('catalog').catch(()=>null);if(updated&&authenticated){catalog=updated;features();}}},2000);
      }
    }catch(e){if(authenticated)error(e.message);}
  }
  async function refresh(){
    const mine=++generation;
    try{const data=await api('catalog');if(!authenticated||mine!==generation)return;catalog=data;error('');features();actions();
      let dl=el('management-group-options');if(!dl){dl=node('datalist');dl.id='management-group-options';document.body.append(dl);}dl.replaceChildren();for(const gid of data.groups){const o=node('option');o.value=gid;dl.append(o);}await jobs();
    }catch(e){if(authenticated)error(e.message);}
  }
  function clear(){generation++;clearTimeout(poll);catalog=null;busy.clear();for(const id of ['management-features','management-categories','management-actions','management-jobs'])el(id)?.replaceChildren();el('management-group-options')?.remove();}
  window.addEventListener('hashchange',chooseView);
  document.addEventListener('DOMContentLoaded',()=>{el('management-refresh').onclick=refresh;el('management-jobs-refresh').onclick=jobs;el('management-search').oninput=actions;});
  return {activate:chooseView,clear};
})();
