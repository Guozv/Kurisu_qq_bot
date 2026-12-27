"use strict";
window.KurisuStickers=(()=>{
  let root=null,catalog=null,submit=null,query='',offset=0,reviewOnly=false,timer=null,generation=0,openGeneration=0,dialog=null,dirty=false,options={};
  const node=(tag,value,cls)=>{const n=document.createElement(tag);if(value!==undefined)n.textContent=value;if(cls)n.className=cls;return n;};
  const api=async(path='',body)=>(await request('/api/management/stickers'+path,body===undefined?{}:{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})).json();
  const names={title:'简短名称',visual:'画面与动作',visible_text:'图中文字',meaning:'表达含义',use_cases:'适用场景（每行一条）',avoid_cases:'不适用场景（每行一条）',style:'语气与风格',keywords:'检索词（每行一条）',uncertainty:'尚不确定的内容'};
  const arrays=new Set(['use_cases','avoid_cases','keywords']);
  const statuses={missing:'待补全',queued:'排队中',running:'正在识别',ready:'说明可用',needs_review:'需人工检查',failed:'识别失败'};
  const reasons={disabled:'自动配图已关闭',not_conversation:'本轮不属于简短闲聊',explicit_or_formal:'用户要求纯文字或固定格式',selector_unavailable:'选择模型不可用',sending:'上一张图片仍在发送',cooldown:'表情冷却中',frequency:'避免连续配图',no_candidates:'没有可用的已说明图片',not_suitable:'当前语境不适合配图',no_match:'没有贴切的候选',not_selected:'本轮使用纯文字',invalid_selection:'选择结果未通过检查',selector_timeout:'选图超时，正文已正常发送',selector_error:'选择器暂不可用',candidate_changed:'候选图片或备注已变化',matched:'已选中图片',sent:'发送回执已确认',send_failed:'图片发送失败',send_uncertain:'图片发送结果不明，不会自动重发',send_skipped:'发送前权限或资料已变化'};
  const errorNames={TimeoutError:'识别超时，可重试',LLMUnavailable:'视觉模型暂不可用',ProfileError:'生成的说明不完整，可重试',ValueError:'识别结果格式不完整，可重试',OSError:'图片读取失败'};
  const button=(text,action,cls='')=>{const b=node('button',text,'button button-quiet '+cls);b.type='button';b.onclick=action;return b;};
  function message(value,error=false){if(!root)return;const n=root.querySelector('.sticker-message');if(n){n.textContent=value;n.className='sticker-message '+(error?'error-message':'save-notice');}}
  async function action(fn){try{await fn();}catch(e){if(authenticated)message(e.message,true);}}
  function valid(mine){return authenticated&&root?.isConnected&&mine===generation;}
  async function mount(target,data,submitAction,settings={}){
    clear();root=target;catalog=data;submit=submitAction;query='';offset=0;reviewOnly=false;options=settings;
    root.append(node('h3','表情图片与详细说明'),node('p','按画面、含义和适用场景检索；人工备注优先。补全说明不会向 QQ 发送消息。','muted'));
    const toolbar=node('div',undefined,'sticker-toolbar'),search=node('input');search.type='search';search.placeholder='搜索图片内容、文字或使用场景';search.setAttribute('aria-label','搜索表情说明');
    search.oninput=()=>{clearTimeout(timer);query=search.value.trim();offset=0;timer=setTimeout(load,250);};toolbar.append(search);
    const review=button('只看需检查',()=>{
      reviewOnly=!reviewOnly;offset=0;
      review.textContent=reviewOnly?'查看全部图片':'只看需检查';
      review.setAttribute('aria-pressed',String(reviewOnly));
      load();
    });
    review.setAttribute('aria-pressed','false');toolbar.append(review);
    toolbar.append(button('补全缺失说明',()=>action(async()=>{const data=await api('/describe',{});message('已安排 '+data.queued+' 张图片补全说明。');await load();})),button('刷新进度',load));root.append(toolbar);
    root.append(node('p','', 'sticker-message save-notice'),node('p','正在读取…','sticker-progress'),node('div',undefined,'sticker-policy'),node('div',undefined,'sticker-gallery'),node('div',undefined,'sticker-pages'));
    const diagnostics=node('details',undefined,'sticker-diagnostics');diagnostics.append(node('summary','最近配图记录与未配图原因'));
    diagnostics.ontoggle=()=>{if(diagnostics.open)loadDiagnostics(diagnostics);};root.append(diagnostics);
    await Promise.all([load(),options.group==null?loadPolicy():Promise.resolve()]);
  }
  async function load(){
    const mine=++generation;
    try{const data=await api('?query='+encodeURIComponent(query)+'&offset='+offset+(reviewOnly?'&review_only=true':'')+(options.group!=null?'&group='+encodeURIComponent(options.group):''));if(!valid(mine))return;
      const progress=root.querySelector('.sticker-progress');progress.replaceChildren(node('span',Object.entries(data.progress).map(([state,count])=>(statuses[state]||state)+' '+count).join(' · ')||'暂无图片'));
      progress.append(button(data.paused?'继续识别任务':'暂停识别任务',()=>action(async()=>{await api('/describe/pause',{paused:!data.paused});await load();})));
      const gallery=root.querySelector('.sticker-gallery');gallery.replaceChildren();
      for(const item of data.items){const meta=item.effective,card=node('article',undefined,'sticker-tile'),image=node('img');image.src='/api/management/stickers/'+item.id+'/image';image.alt=meta.title||item.name||'表情';image.loading='lazy';
        card.append(image,node('strong',meta.title||item.name||'待命名图片'),node('small','#'+item.id+' · '+(statuses[item.status]||item.status)+(Object.keys(item.manual).length?' · 有人工备注':'')));
        if(item.status==='needs_review')card.append(node('p','已停止自动发送 · '+(item.review_reason||'等待审核'),'help-note'));
        else if(!item.auto_enabled)card.append(node('small','已手动关闭自动配图'));
        if(meta.meaning)card.append(node('p',meta.meaning,'sticker-summary'));
        if(meta.use_cases?.length)card.append(node('p',meta.use_cases.slice(0,2).join('；'),'sticker-scene'));
        if(item.error)card.append(node('p',errorNames[item.error]||'识别失败，可重试','error-message'));
        card.append(button('查看／编辑说明',()=>open(item.id)));
        if(options.send)card.append(button(options.group?'发送到本群':'发送图片',()=>options.send(item)));
        card.append(button('删除',()=>action(async()=>{await submit(catalog.actions.find(a=>a.id==='sticker.delete'),{job:String(item.id),group:item.group_id},null);await load();}),'button-danger'));
        gallery.append(card);
      }
      if(!data.items.length)gallery.append(node('p','没有匹配的图片。','empty-state'));
      const pages=root.querySelector('.sticker-pages');pages.replaceChildren(node('span','共 '+data.total+' 张 · 第 '+(Math.floor(offset/40)+1)+' 页'));
      if(offset)pages.append(button('上一页',()=>{offset=Math.max(0,offset-40);load();}));
      if(offset+40<data.total)pages.append(button('下一页',()=>{offset+=40;load();}));
    }catch(e){if(authenticated&&root?.isConnected)message(e.message,true);}
  }
  async function loadPolicy(){
    const target=root?.querySelector('.sticker-policy');if(!target)return;
    try{const data=await api('/policy');if(!authenticated||!target.isConnected)return;
      target.replaceChildren(node('h4','自动配图设置'));
      if(!data.library_enabled)target.append(node('p','表情库总开关已关闭，自动配图暂停。','muted'));
      else if(!data.global.enabled)target.append(node('p','全局自动配图已关闭，各群设置保留但暂不生效。','muted'));
      const form=node('form',undefined,'sticker-policy-form'),scope=node('select'),level=node('select'),enabled=node('input');enabled.type='checkbox';scope.setAttribute('aria-label','自动配图作用范围');level.setAttribute('aria-label','自动配图频率');
      const global=node('option','全局默认（含主人私聊）');global.value='0';scope.append(global);
      for(const g of data.groups){const o=node('option',(catalog.group_names?.[g.group_id]||'QQ群')+' · '+g.group_id);o.value=g.group_id;scope.append(o);}
      for(const [value,label] of [['default','继承全局'],['restrained','克制'],['normal','适中'],['active','活跃']]){const o=node('option',label);o.value=value;level.append(o);}
      function fill(){const g=data.groups.find(g=>g.group_id===scope.value),config=g?g.override:data.global;enabled.checked=config.enabled??true;level.value=config.level||'default';level.querySelector('[value=default]').disabled=!g;}
      scope.onchange=fill;fill();const label=node('label',undefined,'inline-check');label.append(enabled,node('span','自动配图'));
      const save=node('button','保存设置','button button-primary');save.type='submit';form.append(scope,label,level,save);
      form.onsubmit=event=>{event.preventDefault();save.disabled=true;action(async()=>{await api('/policy',{group_id:scope.value,enabled:enabled.checked,level:level.value});message('配图设置已保存，接话频率保持不变。');await loadPolicy();}).finally(()=>{save.disabled=false;});};target.append(form);
    }catch(e){if(authenticated)message(e.message,true);}
  }
  async function open(id){
    const mine=++openGeneration;
    try{const item=await api('/'+id);if(!authenticated||!root?.isConnected||mine!==openGeneration)return;
      dialog?.remove();dirty=false;dialog=node('dialog',undefined,'sticker-dialog');const current=dialog;
      const header=node('div',undefined,'sticker-dialog-heading');header.append(node('h2',item.effective.title||item.name||'图片说明'),button('关闭',()=>{if(!dirty||confirm('放弃未保存的说明修改？'))current.close();}));dialog.append(header);
      const preview=node('img');preview.src='/api/management/stickers/'+id+'/image';preview.alt=item.effective.title||'表情预览';preview.className='sticker-detail-image';dialog.append(preview,node('p','自动说明与人工修改独立保存；重新识别不会覆盖已修改的字段。','muted'));
      const status=node('p',statuses[item.status]||item.status,'sticker-edit-status');dialog.append(status);
      if(item.status==='needs_review')dialog.append(node('p',(item.review_reason||'待审核')+'。本图仅供手动管理和发送。确认是表情包后可重新识别，通过审核才会恢复自动配图。','help-note'));
      const form=node('form',undefined,'sticker-note-form'),changed=new Set(),inputs={};let enabledChanged=false;
      for(const [key,label] of Object.entries(names)){const wrap=node('label',label),input=node(key==='title'?'input':'textarea');input.name=key;input.value=arrays.has(key)?(item.effective[key]||[]).join('\n'):item.effective[key]||'';input.maxLength=arrays.has(key)?900:400;input.oninput=()=>{dirty=true;changed.add(key);};wrap.append(input,node('small',key in item.manual?'人工备注':'自动生成'));form.append(wrap);inputs[key]=input;}
      const auto=node('label',undefined,'inline-check'),check=node('input');check.type='checkbox';check.name='auto_enabled';check.checked=item.auto_enabled;check.onchange=()=>{dirty=true;enabledChanged=true;};auto.append(check,node('span','允许参与自动配图（仍须通过图片审核）'));form.append(auto);
      const controls=node('div',undefined,'control-actions'),save=node('button','保存说明','button button-primary');save.type='submit';controls.append(save);
      const refresh=button('加载最新版本，保留编辑',()=>action(async()=>{const fresh=await api('/'+id);if(!authenticated||dialog!==current)return;const conflicts=[];for(const key of Object.keys(names)){if(changed.has(key)){if(JSON.stringify(item.effective[key])!==JSON.stringify(fresh.effective[key]))conflicts.push(names[key]+'的最新值：'+(arrays.has(key)?(fresh.effective[key]||[]).join('；'):fresh.effective[key]||'空'));}else inputs[key].value=arrays.has(key)?(fresh.effective[key]||[]).join('\n'):fresh.effective[key]||'';}if(!enabledChanged)check.checked=fresh.auto_enabled;Object.assign(item,fresh);status.textContent='已加载最新版本，编辑内容仍保留，请核对后保存。'+(conflicts.length?'\n'+conflicts.join('\n'):'');refresh.hidden=true;}));refresh.hidden=true;controls.append(refresh);
      controls.append(button('重新识别这张图',()=>action(async()=>{const result=await api('/describe',{ids:[id],retry:true});status.textContent=result.queued?'已加入重新识别队列；人工备注保留。':'正在排队识别。';})),button('撤销人工备注',()=>action(async()=>{if(!confirm('移除这张图片的人工备注，恢复显示自动说明？'))return;await api('/'+id+'/annotation',{manual:{},auto_enabled:check.checked,revision:item.revision,operation_id:crypto.randomUUID()});dirty=false;current.close();await open(id);await load();}),'button-danger'));
      form.append(controls);form.onsubmit=async event=>{event.preventDefault();save.disabled=true;try{const manual={...item.manual};for(const key of changed){const value=arrays.has(key)?inputs[key].value.split('\n').map(s=>s.trim()).filter(Boolean):inputs[key].value.trim();if(JSON.stringify(value)===JSON.stringify(item.automatic[key]??(arrays.has(key)?[]:'')))delete manual[key];else manual[key]=value;}
        await api('/'+id+'/annotation',{manual,auto_enabled:check.checked,revision:item.revision,operation_id:crypto.randomUUID()});dirty=false;current.close();message('说明已保存。仅审核通过且已开启自动配图的图片会参与选图。');await load();
      }catch(e){status.textContent=e.message;status.className='sticker-edit-status error-message';refresh.hidden=e.status!==409;}finally{save.disabled=false;}};
      dialog.append(form);dialog.addEventListener('cancel',event=>{if(dirty&&!confirm('放弃未保存的说明修改？'))event.preventDefault();});dialog.addEventListener('close',()=>{current.remove();if(dialog===current){dialog=null;dirty=false;}});document.body.append(dialog);dialog.showModal();
    }catch(e){if(authenticated)message(e.message,true);}
  }
  async function loadDiagnostics(target){
    try{const data=await api('/diagnostics');if(!authenticated||!target.isConnected)return;target.querySelectorAll('p').forEach(n=>n.remove());
      for(const item of data.items){const stamp=new Date(item.at*1000).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false});target.append(node('p',stamp+' · '+(item.group_id?'群 '+item.group_id:'主人私聊')+' · '+(reasons[item.reason]||'本轮使用纯文字')+(item.asset_id?' · 图片 #'+item.asset_id:'')));}
      if(!data.items.length)target.append(node('p','新流程还没有配图记录。'));
    }catch(e){if(authenticated)message(e.message,true);}
  }
  function clear(){generation++;openGeneration++;clearTimeout(timer);dialog?.remove();dialog=null;dirty=false;root=null;}
  window.addEventListener('beforeunload',event=>{if(dirty){event.preventDefault();event.returnValue='';}});
  function canLeave(){return !dirty||window.confirm('当前有未保存的表情说明，放弃这些编辑？');}
  return {mount,clear,canLeave};
})();
