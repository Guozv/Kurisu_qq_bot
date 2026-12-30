"use strict";
window.KurisuProfiles = (() => {
  let groups=[],group='',selected=null,dirty=false,generation=0,offset=0,searchTimer=null;
  const el=id=>document.getElementById(id);
  const node=(tag,value,cls)=>{const n=document.createElement(tag);if(value!==undefined)n.textContent=value;if(cls)n.className=cls;return n;};
  const api=async(path,body)=>(await request('/api/profiles/'+path,body===undefined?{}:{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})).json();
  const stamp=value=>value?new Date(value*1000).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false}):'暂无';
  const kinds={fact:'事实',observation:'互动观察',joke:'群梗',recent:'近期状态',preference:'稳定偏好',temporary:'临时状态'};
  const sources={owner:'主人编辑',self:'本人纠正',auto:'自动学习'};
  function error(value){showMessage('profiles-error',value);if(value)el('profiles-message').textContent='';}
  function cleanSwitch(){return !dirty||window.confirm('当前有未保存的内容，放弃这些编辑？');}
  function button(label,fn,danger=false){const b=node('button',label,'button button-quiet'+(danger?' button-danger':''));b.type='button';b.onclick=fn;return b;}
  function input(form,name,label,value='',kind='text',max=400){
    const wrap=node('label',label),i=node(kind==='textarea'?'textarea':'input');i.name=name;i.value=value;i.maxLength=max;if(kind!=='textarea')i.type=kind;
    i.oninput=()=>{dirty=true;};wrap.append(i);form.append(wrap);return i;
  }
  async function mutate(operation,payload,uid=selected?.user_id,revision=selected?.document.revision){
    error('');
    const result=await api('mutate',{group_id:group,user_id:uid,operation,payload,revision,operation_id:crypto.randomUUID()});
    if(!authenticated)return result;
    dirty=false;el('profiles-message').textContent='已保存。新的回复会使用更新后的画像。';
    return result;
  }
  async function members(){
    const mine=++generation;if(!group)return;
    try{const data=await api('groups/'+group+'/members?query='+encodeURIComponent(el('profiles-search').value.trim())+'&offset='+offset);if(!authenticated||mine!==generation)return;
      const target=el('profiles-members');target.replaceChildren();
      for(const m of data.items){const b=node('button',undefined,'member-button');b.type='button';b.setAttribute('aria-current',String(selected?.user_id===m.user_id));b.append(node('strong',m.name),node('small',m.user_id+' · '+(m.kind==='bot'?'机器人':m.facts+' 条动态信息')+(m.learning?'':' · 学习暂停')));b.onclick=()=>{if(cleanSwitch()){dirty=false;detail(m.user_id);}};target.append(b);}
      if(!data.items.length)target.append(node('p','没有匹配的成员，可添加人工画像。','empty-state'));
      el('profiles-more').hidden=offset+data.items.length>=data.total&&offset===0;
      el('profiles-more').textContent=offset+data.items.length<data.total?'下一页':'返回第一页';
      el('profiles-more').onclick=()=>{offset=offset+data.items.length<data.total?offset+40:0;members();};
    }catch(e){if(authenticated)error(e.message);}
  }
  async function detail(uid){
    const mine=++generation;
    try{const data=await api('groups/'+group+'/members/'+uid);if(!authenticated||mine!==generation)return;error('');selected=data;render();}
    catch(e){if(authenticated)error(e.message);}
  }
  function render(){
    if(!selected)return;
    dirty=false;
    const target=el('profiles-detail'),base=selected.base,doc=selected.document,effective=selected.effective;
    target.replaceChildren();
    const header=node('div',undefined,'profile-title'),title=node('div');title.append(node('h2',base.card||base.nickname||'新成员'),node('p','QQ '+selected.user_id+' · 最近更新 '+stamp(doc.updated_at),'muted'));header.append(title);
    header.append(button(doc.learning?'暂停学习':'恢复学习',async()=>{try{await mutate('set_member_learning',{enabled:!doc.learning});await detail(selected.user_id);}catch(e){error(e.message);}}));target.append(header);
    target.append(node('h3','当前生效画像'),node('div',(effective.aliases.length?'常见称呼：'+effective.aliases.join('、')+'\n':'')+(effective.bio||'暂无画像内容。'),'profile-bio'));
    const manual=node('details',undefined,'profile-section');manual.open=true;manual.append(node('summary','人工底稿'));
    const form=node('form',undefined,'control-form');input(form,'nickname','昵称',base.nickname,'text',80);input(form,'card','群名片',base.card,'text',80);input(form,'aliases','别名（用中文或英文逗号分隔）',base.aliases.join('，'),'text',1000);input(form,'bio','简介',base.bio,'textarea',400);
    const kindWrap=node('label','成员类型'),kind=node('select');kind.name='kind';for(const [value,label] of [['human','真人'],['bot','机器人']]){const o=node('option',label);o.value=value;kind.append(o);}kind.value=base.kind;kind.onchange=()=>{dirty=true;};kindWrap.append(kind);form.append(kindWrap);
    const save=node('button','保存人工底稿','button button-primary');save.type='submit';form.append(save);
    form.onsubmit=async event=>{event.preventDefault();save.disabled=true;try{const data=Object.fromEntries(new FormData(form));data.aliases=data.aliases.split(/[,，]/).map(s=>s.trim()).filter(Boolean);await mutate('upsert_base',data);await detail(selected.user_id);members();}catch(e){error(e.message);}finally{save.disabled=false;}};
    manual.append(form);target.append(manual);
    const dynamic=node('section',undefined,'profile-section');
    const activeCount=doc.facts.filter(f=>f.status!=='deleted').length;
    const maxFacts=selected.max_facts||60;
    dynamic.append(node('h3','动态信息（'+activeCount+' / '+maxFacts+'）'),node('p','事实、互动观察和群梗分别保存。超出上限或过期后，未固定的自动学习条目会移入历史画像。','muted'));
    dynamic.append(button('新增一条信息',()=>editFact(dynamic,null)));
    for(const fact of doc.facts){
      if(fact.status==='deleted')continue;
      const card=node('article',undefined,'fact-card');const expired=fact.expires_at&&fact.expires_at<Date.now()/1000;
      card.append(node('span',(kinds[fact.kind]||fact.kind)+' · '+(sources[fact.source]||fact.source)+(fact.pinned?' · 已固定':'')+(fact.status==='candidate'?' · 待更多证据':'')+(expired?' · 已过期':''),'fact-label'),node('p',fact.text));
      if(fact.replaces.length)card.append(node('p','替代旧内容：'+fact.replaces.join('；'),'control-count'));
      const actions=node('div',undefined,'control-actions');
      actions.append(button('编辑',()=>editFact(card,fact)),button('删除',async()=>{if(!confirm('删除这条动态信息？自动学习不会立即恢复同一主题。'))return;try{await mutate('delete_fact',{id:fact.id});await detail(selected.user_id);}catch(e){error(e.message);}},true));card.append(actions);
      if(fact.evidence.length){const evidence=node('details',undefined,'fact-evidence');evidence.append(node('summary','学习依据 · '+fact.evidence.length+' 条'));for(const e of fact.evidence)evidence.append(node('p',stamp(e.at)+'（北京时间）\n“'+e.quote+'”'));card.append(evidence);}
      dynamic.append(card);
    }
    if(!doc.facts.some(f=>f.status!=='deleted'))dynamic.append(node('p','还没有动态信息。','empty-state'));
    dynamic.append(button('清空动态画像',async()=>{if(!confirm('清空该成员全部动态画像和历史画像？人工底稿仍保留。'))return;try{await mutate('clear_dynamic',{});await detail(selected.user_id);}catch(e){error(e.message);}},true));target.append(dynamic);
    const hist=doc.history||{summary:'',items:[],pending:[],needs_compact:false,compacted_at:0,archived_total:0};
    const archiveSec=node('section',undefined,'profile-section');
    archiveSec.append(node('h3','历史画像'));
    const statusParts=['累计归档 '+(hist.archived_total||0)+' 条'];
    if(hist.needs_compact)statusParts.push('待压缩 '+(hist.pending?.length||0)+' 条');
    if(hist.compacted_at)statusParts.push('最近压缩 '+stamp(hist.compacted_at)+'（北京时间）');
    archiveSec.append(node('p',statusParts.join(' · '),'muted'));
    archiveSec.append(node('div',hist.summary||'暂无压缩摘要，条目溢出或过期后会自动整理。','profile-history-summary'));
    const histItems=[...(hist.items||[])].reverse();
    if(histItems.length){
      const listWrap=node('details',undefined,'fact-evidence');
      listWrap.append(node('summary','已归档条目 · '+histItems.length+' 条'));
      for(const item of histItems){
        const card=node('article',undefined,'fact-card');
        const reasonLabel=item.reason==='expired'?'过期归档':'溢出归档';
        card.append(node('span',(kinds[item.kind]||item.kind)+' · '+reasonLabel+' · '+stamp(item.archived_at),'fact-label'),node('p',item.text));
        const acts=node('div',undefined,'control-actions');
        acts.append(button('恢复到活跃动态',async()=>{try{await mutate('restore_history_item',{id:item.id});await detail(selected.user_id);}catch(e){error(e.message);}}));
        card.append(acts);
        listWrap.append(card);
      }
      archiveSec.append(listWrap);
    }else{
      archiveSec.append(node('p','暂无归档条目。','empty-state'));
    }
    archiveSec.append(button('仅清空历史画像',async()=>{if(!confirm('仅清空该成员的历史画像摘要与归档条目？活跃动态与人工底稿仍保留。'))return;try{await mutate('clear_history',{});await detail(selected.user_id);}catch(e){error(e.message);}},true));
    target.append(archiveSec);
    const history=node('details',undefined,'profile-section');history.append(node('summary','修改记录与版本恢复'));let loaded=false;
    history.ontoggle=async()=>{if(!history.open||loaded)return;loaded=true;const requested=selected.user_id,gid=group;try{const data=await api('groups/'+gid+'/members/'+requested+'/history');if(!authenticated||selected?.user_id!==requested||group!==gid)return;
      for(let i=0;i<data.items.length;i++){const version=data.items[i],previous=data.items[i+1],card=node('article',undefined,'profile-history');
        card.append(node('strong','版本 '+version.revision+' · '+stamp(version.at)),node('p',version.actor==='learner'?'自动学习':version.actor.startsWith('owner:')?'主人修改':version.actor.startsWith('member:')?'本人纠正':'系统记录','muted'));
        const summary=s=>s?[(s.base?.bio||''),...(s.document?.facts||[]).filter(f=>f.status==='active').map(f=>(kinds[f.kind]||'信息')+'：'+f.text),s.document?.history?.summary?'历史画像：'+s.document.history.summary:''].filter(Boolean).join('\n'):'无';
        const diff=node('details');diff.append(node('summary','查看前后内容'),node('h4','修改前'),node('pre',summary(previous?.snapshot)),node('h4','修改后'),node('pre',summary(version.snapshot)));card.append(diff);
        if(version.revision!==doc.revision)card.append(button('恢复此版本',async()=>{if(!confirm('将当前成员的人工与动态画像恢复到版本 '+version.revision+'？恢复会产生新的版本记录。'))return;try{await mutate('restore_version',{revision:version.revision});await detail(selected.user_id);}catch(e){error(e.message);}},true));history.append(card);
      }
      if(!data.items.length)history.append(node('p','暂无修改记录。','empty-state'));
    }catch(e){loaded=false;error(e.message);}};target.append(history);
  }
  function editFact(container,fact){
    const existing=el('profiles-detail').querySelector('.fact-editor');
    if(existing){existing.scrollIntoView({behavior:'smooth',block:'nearest'});return;}
    if(dirty){if(!cleanSwitch())return;render();container=el('profiles-detail');}
    const baseControls=[...el('profiles-detail').querySelectorAll('.control-form input,.control-form textarea,.control-form select,.control-form button')];
    for(const control of baseControls)control.disabled=true;
    const form=node('form',undefined,'control-form fact-editor');
    input(form,'topic','主题',fact?.topic||'','text',80);input(form,'text','内容',fact?.text||'','textarea',240);
    const label=node('label','类型'),kind=node('select');kind.name='kind';for(const [value,name] of Object.entries(kinds)){const o=node('option',name);o.value=value;kind.append(o);}kind.value=fact?.kind||'fact';label.append(kind);form.append(label);
    input(form,'alias','新增别名（可选）',fact?.alias||'','text',60);input(form,'replaces','明确替代的旧句或旧别名（每行一条）',(fact?.replaces||[]).join('\n'),'textarea',2000);
    const pinnedLabel=node('label',undefined,'inline-check'),pinned=node('input');pinned.type='checkbox';pinned.name='pinned';pinned.checked=fact?.pinned??true;pinnedLabel.append(pinned,node('span','固定这条信息，自动学习不能改写'));form.append(pinnedLabel);
    const controls=node('div',undefined,'control-actions'),save=node('button','保存信息','button button-primary');save.type='submit';controls.append(save,button('取消',()=>{form.remove();dirty=false;for(const control of baseControls)control.disabled=false;}));form.append(controls);
    form.onsubmit=async event=>{event.preventDefault();save.disabled=true;try{const data=Object.fromEntries(new FormData(form));data.pinned=pinned.checked;data.replaces=data.replaces.split('\n').map(s=>s.trim()).filter(Boolean);if(fact)data.id=fact.id;await mutate('upsert_fact',data);await detail(selected.user_id);}catch(e){error(e.message);}finally{save.disabled=false;}};
    container.append(form);form.scrollIntoView({behavior:'smooth',block:'nearest'});
  }
  async function activate(){
    if(dirty)return;
    const mine=++generation;
    try{const data=await api('groups');if(!authenticated||mine!==generation)return;groups=data.groups;const select=el('profiles-group');select.replaceChildren();for(const item of groups){const o=node('option',(item.name||item.group_id)+' · '+item.members+' 人'+(item.enabled?'':' · 画像未开启'));o.value=item.group_id;select.append(o);}group=groups.some(g=>g.group_id===group)?group:groups[0]?.group_id||'';select.value=group;learningLabel();await members();}
    catch(e){if(authenticated)error(e.message);}
  }
  function learningLabel(){const entry=groups.find(g=>g.group_id===group),available=entry?.profiles_enabled&&entry?.learning_enabled;el('profiles-learning').textContent=!entry?.enabled?'请先开启该群画像':!available?'画像或学习总开关已关闭':entry.learning?'暂停群自动学习':'开启群自动学习';el('profiles-learning').disabled=!entry?.enabled||!available;}
  function clear(){generation++;clearTimeout(searchTimer);groups=[];group='';selected=null;dirty=false;for(const id of ['profiles-group','profiles-members','profiles-detail'])el(id)?.replaceChildren();if(el('profiles-message'))el('profiles-message').textContent='';}
  function bind(){
    el('profiles-group').onchange=()=>{if(!cleanSwitch()){el('profiles-group').value=group;return;}dirty=false;group=el('profiles-group').value;selected=null;offset=0;el('profiles-detail').replaceChildren(node('p','选择成员查看画像。','empty-state'));learningLabel();members();};
    el('profiles-search').oninput=()=>{clearTimeout(searchTimer);offset=0;searchTimer=setTimeout(members,250);};
    el('profiles-refresh').onclick=async()=>{if(cleanSwitch()){const uid=selected?.user_id;dirty=false;await activate();if(uid)await detail(uid);}};
    el('profiles-learning').onclick=async()=>{const item=groups.find(g=>g.group_id===group);if(!item)return;try{await mutate('set_group_learning',{enabled:!item.learning},'0',item.revision);await activate();}catch(e){error(e.message);}};
    el('profiles-add').onclick=()=>{if(group&&cleanSwitch())location.hash='#group/'+group+'/members';};
  }
  if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',bind,{once:true});
  else bind();
  window.addEventListener('beforeunload',event=>{if(dirty){event.preventDefault();event.returnValue='';}});
  async function openMember(gid,uid,member={}){
    clear();group=String(gid);selected=null;await detail(String(uid));
    if(selected&&!selected.base.nickname&&!selected.base.card){
      selected.base.nickname=member.nickname||member.name||'';selected.base.card=member.card||'';render();
    }
  }
  return {activate,clear,openMember,canLeave:cleanSwitch};
})();
