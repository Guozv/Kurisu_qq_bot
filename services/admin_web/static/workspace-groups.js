"use strict";
window.KurisuGroupWorkspace=(()=>{
  const U=window.KurisuUI;
  async function render(data,route,token){
    const root=U.el('workspace-content');root.replaceChildren();const gid=route.group;
    if(!data.group.allowed){const c=U.card('这个群尚未授权','允许后，可以设置本群的接话、成员画像和订阅。');c.append(U.button('允许机器人使用此群',()=>U.job('ui.group.access',{group:gid,enabled:true},{label:'授权当前群'}),{primary:true}));root.append(c);return;}
    if(route.tab==='settings')settings(data,gid,root);
    else if(route.tab==='reasoning')await window.KurisuReasoning.render(root,data,route,token);
    else if(route.tab==='runtime')await window.KurisuRuntime.render(root,data,route,token);
    else if(route.tab==='quiz')await window.KurisuQuiz.render(root,gid,token);
    else if(route.tab==='interaction')await window.KurisuInteraction.render(root,data,route,token);
    else if(route.tab==='memories')await window.KurisuMemories.render(root,data,route,token);
    else if(route.tab==='members')await members(data,gid,root,token);
    else if(route.tab==='member')await profile(data,gid,route.member,root,token);
    else if(route.tab==='subscriptions')await subscriptions(data,gid,root,token);
    else if(route.tab==='tasks')await window.KurisuGlobalWorkspace.tasks(gid,root,token);
    else if(route.tab==='stickers')await window.KurisuGlobalWorkspace.stickers(gid,root,token);
    else settings(data,gid,root);
  }
  function imageStats(parent, stats = {}) {
    const panel = U.node('details', undefined, 'image-stats');
    panel.append(U.node('summary', '近期群图读取统计'));
    const metrics = U.node('dl', undefined, 'image-metrics');
    const rate = (value, total) => total ? ((value || 0) * 100 / total).toFixed(1) + '%' : '—';
    const items = [
      ['工具调用', stats.calls || 0],
      ['工具成功率', rate(stats.successes, stats.calls)],
      ['送入模型', (stats.sent || 0) + ' 张'],
      ['未能读取', (stats.failed || 0) + ' 张'],
      ['缓存命中率', rate(stats.cache_hits, stats.requested)],
      ['平均取图耗时', stats.batches ? Math.round(stats.elapsed_ms / stats.batches) + ' ms' : '—'],
    ];
    for (const [label, value] of items) {
      const item = U.node('div');
      item.append(U.node('dt', label), U.node('dd', String(value)));
      metrics.append(item);
    }
    panel.append(metrics, U.node('p', '累计统计本群历史图片。工具成功表示至少取回一张。张数和耗时也包含明确指定的历史图。', 'muted'));
    parent.append(panel);
  }
  function settings(data,gid,root){
    const scope=U.node('p','以下设置只作用于 '+data.group.name+'。全局总开关关闭时，本群设置会保留。','scope-notice');root.append(scope);
    const chat=U.card('聊天后端');
    chat.append(U.segments('本群使用', [['default','跟随全局'],['deepseek','DeepSeek'],['gpt','GPT']],data.backend.override,
      value=>U.job('ui.group.backend',{group:gid,backend:value},{label:'切换本群后端'}),
      '当前生效：'+(data.backend.effective==='gpt'?'GPT':'DeepSeek')+'；GPT 的具体模型由全局设置统一管理。'));
    chat.append(U.link('查看全局模型','#global/models','control-link'));
    imageStats(chat, data.group_image_stats);
    root.append(chat);
    window.KurisuHybrid.render(root, data.hybrid, gid);
    const auto=U.card('自动接话');
    auto.append(U.toggle('允许本群主动接话',data.autoreply.enabled,value=>U.job('ui.group.autoreply',{group:gid,changes:{enabled:value}},{label:'更新自动接话'}),
      !data.flags.chat?'全局聊天已关闭，当前不会接话。':!data.flags.autoreply?'全局自动接话已关闭，本群设置暂不生效。':'关闭后仍可通过 @ 机器人进行正常对话。'));
    auto.append(U.segments('接话积极度',[['low','低'],['normal','标准'],['high','高']],data.autoreply.level,value=>U.job('ui.group.autoreply',{group:gid,changes:{level:value}},{label:'更新接话档位'})));
    auto.append(U.stepper('两次自动回复之间至少间隔',data.autoreply.cooldown,data.limits.cooldown,value=>U.job('ui.group.autoreply',{group:gid,changes:{cooldown:value}},{label:'更新回复冷却'})));
    auto.append(U.stepper('接话判断间隔',data.autoreply.check_interval,data.limits.check_interval,value=>U.job('ui.group.autoreply',{group:gid,changes:{check_interval:value}},{label:'更新判断间隔'})));chat.before(auto);
    const urlCfg=data.url_auto_summary||{enabled:false,cooldown:30,include_share_cards:true,blocked_domains:[]};
    const urlStats=data.url_auto_summary_stats||{};
    const urlCard=U.card('群内链接自动概括','独立于自动接话。默认使用 DeepSeek，混合模式可先用 Qwen 概括。失败、重复或冷却时静默跳过。');
    urlCard.append(U.toggle('开启本群链接自动概括',urlCfg.enabled,value=>U.job('ui.group.url_auto_summary',{group:gid,changes:{enabled:value}},{label:'更新链接自动概括'}),
      !data.flags.linkreader?'全局链接阅读已关闭，当前不会解析。':!data.flags.url_auto_summary?'全局链接自动概括已关闭，本群设置暂不生效。':'纯链接解析失败、重复或冷却时静默结束，不会转交 GPT。'));
    urlCard.append(U.toggle('同时解析 QQ 分享卡片链接',urlCfg.include_share_cards,value=>U.job('ui.group.url_auto_summary',{group:gid,changes:{include_share_cards:value}},{label:'更新卡片解析开关'})));
    urlCard.append(U.stepper('两次自动概括至少间隔',urlCfg.cooldown,(data.limits&&data.limits.url_cooldown)||[5,3600],value=>U.job('ui.group.url_auto_summary',{group:gid,changes:{cooldown:value}},{label:'更新链接冷却'})));
    const domLabel=U.node('label','域名黑名单（每行或逗号分隔，自动匹配子域名）','muted');
    const domInput=U.node('textarea',undefined,'workspace-input');domInput.rows=3;domInput.value=(urlCfg.blocked_domains||[]).join('\n');domInput.placeholder='example.com\nm.example.org';domInput.setAttribute('aria-label','域名黑名单');
    const domBtn=U.button('保存域名黑名单',()=>{
      const domains=domInput.value.split(/[\s,，;；]+/).map(s=>s.trim()).filter(Boolean);
      U.job('ui.group.url_auto_summary',{group:gid,changes:{blocked_domains:domains}},{label:'保存域名黑名单'});
    });
    const domRow=U.node('div',undefined,'control-actions');domRow.append(domBtn);
    urlCard.append(domLabel,domInput,domRow);
    const statLine='累计：已发送 '+(urlStats.sent||0)+' · 不确定 '+(urlStats.uncertain||0)+' · 解析 '+(urlStats.parsed||0)+' · 模型调用 '+(urlStats.llm_calls||0)+' · 冷却跳过 '+(urlStats.skipped_cooldown||0)+' · 重复跳过 '+(urlStats.skipped_duplicate||0)+' · 黑名单跳过 '+(urlStats.skipped_blocked_domain||0)+' · 并发跳过 '+(urlStats.skipped_busy||0)+' · 不可读 '+(urlStats.skipped_unreadable||0)+' · 低质量 '+(urlStats.skipped_low_quality||0)+' · 模型异常 '+(urlStats.skipped_llm_error||0)+' · 权限撤销 '+(urlStats.skipped_revoked||0)+' · 发送失败 '+(urlStats.send_failed||0);
    if(urlStats.today_date)urlCard.append(U.node('p','今日（'+urlStats.today_date+' 北京时间）：解析 '+(urlStats.today_parsed||0)+' · 模型调用 '+(urlStats.today_llm_calls||0)+' · 已发送 '+(urlStats.today_sent||0),'muted'));
    urlCard.append(U.node('p',statLine,'muted'));
    if(urlStats.last_sent_at)urlCard.append(U.node('p','最近发送：'+U.stamp(urlStats.last_sent_at),'muted'));
    if(urlStats.last_skip_reason)urlCard.append(U.node('p','最近跳过：'+urlStats.last_skip_reason+'（'+U.stamp(urlStats.last_skip_at||0)+'）','muted'));
    root.append(urlCard);
    const stickers=U.card('聊天配图','只给已经发出的闲聊回复配图，不增加接话次数。'),override=data.stickers.override;
    stickers.append(U.toggle('本群允许自动配图',override.enabled??true,value=>U.job('ui.group.stickers',{group:gid,enabled:value,level:override.level||'default'},{label:'更新本群配图'}),
      '当前生效：'+(data.stickers.effective.enabled&&data.flags.sticker?'开启':'关闭（请同时留意全局开关）')));
    stickers.append(U.segments('配图频率',[['default','跟随全局'],['restrained','克制'],['normal','适中'],['active','活跃']],override.level||'default',value=>U.job('ui.group.stickers',{group:gid,enabled:override.enabled??true,level:value},{label:'更新本群配图频率'})));auto.after(stickers);
    const profiles=U.card('群友画像');profiles.append(U.toggle('在回复中使用本群画像',data.profiles.enabled,value=>U.job('ui.group.profiles',{group:gid,enabled:value},{label:'更新画像开关'})));
    profiles.append(U.toggle('自动学习本群新消息',data.profiles.learning,value=>U.job('ui.group.learning',{group:gid,enabled:value},{label:'更新画像学习'}),data.flags.group_profile_learning?'人工底稿保留，动态信息单独记录。':'全局画像学习已暂停。'));
    profiles.append(U.link('查看群成员与画像','#group/'+gid+'/members'));root.append(profiles);
    const danger=U.card('记忆与授权','清空记忆与移除授权会影响群资料，请核对目标。');
    danger.append(U.link('查看三层记忆','#group/'+gid+'/memories'),U.button('管理共享摘要与长期记忆',()=>memories(gid,data.group.name)));
    danger.append(U.button('清空本群聊天与动态画像',()=>U.job('ui.group.reset',{group:gid},{label:'清空本群记忆',confirm:'清空「'+data.group.name+'」的聊天记忆、动态画像和图片缓存？人工底稿保留。'}),{danger:true}),U.node('p','移除授权会清理本群配置、画像、订阅和待发通知；暂停主动接话请使用上面的开关。','muted'),U.button('移除此群授权',()=>U.job('ui.group.access',{group:gid,enabled:false},{label:'移除群授权',confirm:'从允许名单移除「'+data.group.name+'」？该群配置、人工与动态画像、订阅和待发通知将被清理。'}),{danger:true}));danger.append(U.button('清空本群全部画像',()=>U.job('ui.group.clear_profiles',{group:gid},{label:'清空本群画像',confirm:'删除「'+data.group.name+'」所有人工底稿与动态画像，并关闭本群画像？聊天记忆仍保留。'}),{danger:true}));const advanced=U.node('details',undefined,'workspace-card danger-area');
    advanced.append(U.node('summary','危险操作 · 记忆与授权'),danger);root.append(advanced);
  }
  async function memories(gid,groupName){
    const d=U.dialog('群聊记忆 · '+groupName);
    const msg=U.node('p','','workspace-notice');msg.hidden=true;msg.setAttribute('role','status');d.error.before(msg);
    const say=(text,isError=false)=>{
      if(isError){d.error.textContent=text||'';msg.textContent='';msg.hidden=true;}
      else{d.error.textContent='';msg.textContent=text||'';msg.hidden=!text;}
    };
    const catLabels={fact:'事实',event:'事件',decision:'约定决定',meme:'群内老梗',discussion:'专题讨论',knowledge:'群内共识'};
    let query='',category='',offset=0;
    const shortBox=U.node('section',undefined,'workspace-card');
    const longBox=U.node('section',undefined,'workspace-card');
    const toolbar=U.node('div',undefined,'workspace-toolbar');
    const search=U.node('input',undefined,'workspace-input');search.type='search';search.placeholder='搜索长期记忆主题、摘要或参与者';search.setAttribute('aria-label','搜索长期记忆');
    const catSelect=U.node('select',undefined,'workspace-select');catSelect.setAttribute('aria-label','筛选记忆类别');
    for(const [val,label] of [['','全部类别'],['fact','事实'],['event','事件'],['decision','约定决定'],['meme','群内老梗'],['discussion','专题讨论'],['knowledge','群内共识']]){
      const o=U.node('option',label);o.value=val;catSelect.append(o);
    }
    const listWrap=U.node('div');
    const pager=U.node('div',undefined,'control-actions');
    const longMeta=U.node('p','','muted');
    const clearLongBtn=U.button('清空长期记忆库',async()=>{
      if(!confirm('清空「'+groupName+'」全部长期记忆条目？此操作不可恢复。'))return;
      try{await U.api('groups/'+gid+'/memories/clear-long',{});offset=0;say('已清空本群长期记忆库。');await load();}
      catch(e){say(e.message,true);}
    },{danger:true});
    toolbar.append(search,catSelect,U.button('搜索',()=>{query=search.value.trim();category=catSelect.value;offset=0;load().catch(e=>say(e.message,true));}));
    longBox.append(U.node('h3','长期记忆库'),longMeta,toolbar,listWrap,pager,clearLongBtn);
    d.body.append(shortBox,longBox);
    let timer=null;
    search.oninput=()=>{clearTimeout(timer);timer=setTimeout(()=>{query=search.value.trim();offset=0;load().catch(e=>say(e.message,true));},250);};
    catSelect.onchange=()=>{category=catSelect.value;offset=0;load().catch(e=>say(e.message,true));};
    async function load(){
      const data=await U.api('groups/'+gid+'/memories?query='+encodeURIComponent(query)+'&category='+encodeURIComponent(category)+'&offset='+offset);
      if(!d.element.isConnected)return;
      shortBox.replaceChildren();
      shortBox.append(U.node('h3','40 条外短期滚动摘要（24 小时内自动注入）'));
      const s=data.short||{summary:'',segments:[],buffered_count:0,updated_at:0};
      shortBox.append(U.node('p','当前缓冲 '+s.buffered_count+' 条 · 有效分段 '+(s.segments?.length||0)+' 段 · 更新时间 '+U.stamp(s.updated_at),'muted'));
      shortBox.append(U.node('div',s.summary||'暂无 40 条外短期摘要（群消息超过 40 条后会在后台自动压缩）。','profile-history-summary'));
      shortBox.append(U.button('清空短期摘要',async()=>{
        if(!confirm('清空「'+groupName+'」的 40 条外短期摘要与缓冲？长期记忆库仍保留。'))return;
        try{await U.api('groups/'+gid+'/memories/clear-short',{});say('已清空本群短期摘要。');await load();}
        catch(e){say(e.message,true);}
      },{danger:true}));
      const l=data.long||{items:[],total:0,max_items:500};
      longMeta.textContent='共 '+l.total+' / '+(l.max_items||500)+' 条。启用自动召回时，回答最多引用 3 条相关记忆。也可由模型按需查询。';
      listWrap.replaceChildren();pager.replaceChildren();
      for(const item of l.items||[]){
        const row=U.row(item.topic,(catLabels[item.category]||item.category)+' · '+item.time_range+(item.participants?.length?' · '+item.participants.join('、'):''));
        row.main.append(U.node('p',item.summary));
        row.actions.append(U.button('删除',async()=>{
          if(!confirm('删除长期记忆「'+item.topic+'」？'))return;
          try{await request('/api/workspace/groups/'+gid+'/memories/'+item.id+'?version='+item.version,{method:'DELETE'});say('已删除该条长期记忆。');await load();}
          catch(e){say(e.message,true);}
        },{danger:true}));
        listWrap.append(row.element);
      }
      if(!(l.items||[]).length)U.empty(listWrap,'暂无匹配的长期记忆。');
      if(offset>0)pager.append(U.button('上一页',()=>{offset=Math.max(0,offset-30);return load();}));
      if(offset+30<l.total)pager.append(U.button('下一页',()=>{offset+=30;return load();}));
    }
    await load();
  }
  async function members(data,gid,root,token){
    const c=U.card('群成员','直接选择成员查看画像或设置权限，无需输入 QQ 号。'),toolbar=U.node('div',undefined,'workspace-toolbar'),search=U.node('input',undefined,'workspace-input');search.type='search';search.placeholder='搜索昵称、名片或别名';search.setAttribute('aria-label','搜索群成员');toolbar.append(search,U.button('刷新成员目录',async()=>{await U.job('ui.refresh',{kind:'members',group:gid},{label:'读取成员目录',refresh:false});await load();}));c.append(toolbar);const state=U.node('p','','directory-state'),list=U.node('div'),pages=U.node('div',undefined,'control-actions');c.append(state,list,pages);root.append(c);let offset=0,seq=0,timer=null,refreshed=false;
    async function load(){const requestId=++seq;const result=await U.api('groups/'+gid+'/members?query='+encodeURIComponent(search.value.trim())+'&offset='+offset);if(!U.live(token)||requestId!==seq)return;
      state.textContent=result.error||('共 '+result.total+' 位 · '+(result.stale?'包含缓存资料':'目录已更新')+' · '+U.stamp(result.at));list.replaceChildren();pages.replaceChildren();
      for(const member of result.items){const row=U.row(member.name,'QQ '+member.id+(member.kind==='bot'?' · 机器人':'')+(member.cached_profile?' · 已存资料':''));row.main.append(U.badge(member.has_profile?'已有画像':'尚未建画像',member.has_profile));
        row.actions.append(U.link('查看三层记忆','#group/'+gid+'/memories/'+member.id));
        row.actions.append(U.link(member.has_profile?'查看／编辑画像':'建立画像','#group/'+gid+'/member/'+member.id));
        row.actions.append(U.button(member.learning?'暂停学习':'恢复学习',async()=>{await U.job('ui.member.setting',{group:gid,user:member.id,setting:'profile_learning',enabled:!member.learning},{label:'更新成员学习',refresh:false});await load();}));
        const more=U.node('details');more.append(U.node('summary','回复与重置权限'));const controls=U.node('div',undefined,'control-actions');
        controls.append(U.button(member.blocked_here?'解除本群回复限制':'禁止回复此成员',async()=>{await U.job('ui.member.setting',{group:gid,user:member.id,setting:'blacklist',enabled:!member.blocked_here},{label:'更新成员回复权限',refresh:false});await load();}));
        if(member.blocked_global)controls.append(U.link('该成员还受全局黑名单限制','#global/blacklist','control-link'));
        controls.append(U.button(member.reset_admin?'撤销整群重置权限':'授予整群重置权限',async()=>{await U.job('ui.member.setting',{group:gid,user:member.id,setting:'reset_admin',enabled:!member.reset_admin},{label:'更新重置权限',confirm:member.reset_admin?'撤销「'+member.name+'」清空本群记忆的权限？':'允许「'+member.name+'」清空整个「'+data.group.name+'」的记忆？',refresh:false});await load();},{disabled:member.owner}));
        more.append(controls);row.main.append(more);list.append(row.element);
      }
      if(!result.items.length)U.empty(list,result.stale?'目录尚未读取，请点击刷新；已有画像仍会保留。':'没有匹配的成员。');
      if(offset)pages.append(U.button('上一页',()=>{offset=Math.max(0,offset-50);return load();}));if(offset+50<result.total)pages.append(U.button('下一页',()=>{offset+=50;return load();}));
      if(!refreshed&&result.stale&&Date.now()/1000-(result.attempted_at||0)>30){refreshed=true;U.job('ui.refresh',{kind:'members',group:gid},{label:'更新成员目录',refresh:false}).then(()=>{if(U.live(token))return load();}).catch(()=>{});}
    }
    search.oninput=()=>{clearTimeout(timer);offset=0;timer=setTimeout(()=>load().catch(e=>U.notice(e.message,true)),250);};await load();
  }
  async function profile(data,gid,uid,root,token){
    const members=await U.api('groups/'+gid+'/members?query='+encodeURIComponent(uid||''));if(!U.live(token))return;
    const member=members.items.find(m=>m.id===uid);if(!member){U.empty(root,'成员不在当前目录中，请返回成员列表刷新。');root.append(U.link('返回成员列表','#group/'+gid+'/members'));return;}
    root.append(U.link('返回成员列表','#group/'+gid+'/members'),U.link('查看三层记忆','#group/'+gid+'/memories/'+uid),U.button('刷新当前画像',async()=>{if(window.KurisuProfiles.canLeave())await window.KurisuProfiles.openMember(gid,uid,member);}));const host=U.mountExisting('console-profiles');host.classList.add('embedded-profiles');await window.KurisuProfiles.openMember(gid,uid,member);
  }
  async function posters(gid,groupName){
    const d=U.dialog('Top 20 海报 · '+groupName),path='top20-posters';
    const msg=U.node('p','','workspace-notice top20-dialog-notice');msg.hidden=true;msg.setAttribute('role','status');d.error.before(msg);
    const say=(text,isError=false)=>{
      if(isError){d.error.textContent=text||'';msg.textContent='';msg.hidden=true;}
      else{d.error.textContent='';msg.textContent=text||'';msg.hidden=!text;}
    };
    const safeButton=(label,cb,opts)=>U.button(label,async()=>{try{await cb();}catch(e){if(d.element.isConnected)say(e.message,true);else if(authenticated)U.notice(e.message,true);}},opts);
    let selected='';
    async function load(){
      const data=await U.api(path+'?group='+gid);
      if(!d.element.isConnected)return;
      d.body.replaceChildren();
      const save=async op=>{const res=await U.api(path,{group:Number(gid),...op});await load();return res;};
      d.body.append(U.toggle('本群接收海报',data.group,async value=>{try{await save({action:'group',value});say('本群海报接收开关已更新。');}catch(e){say(e.message,true);}}),
        U.toggle('全局 · API 自动生成偷谱榜',data.auto,async value=>{try{await save({action:'auto',value});say('全局 API 自动生图开关已更新。');}catch(e){say(e.message,true);}}),
        U.node('p','官方图随文字播报。全局自动生图开关仅用于配置独立图片 API 后的全自动生成与广播；手工上传 Gemini 底图只保存预览，不会自动群发。预览并调整文案后，可选择「仅补发本群」或「推送给已订阅群」。','muted'));
      if(!data.entries.length){U.empty(d.body,'尚无排名');return;}
      const select=U.select(d.body,'年度与选手','entry',data.entries.map(r=>[r.year+'-'+r.rank,r.year+'  #'+r.rank+'  '+r.player]),selected||data.entries[0].year+'-'+data.entries[0].rank);
      const panel=U.node('div');d.body.append(panel);
      const broadcastIds=Array.isArray(data.broadcast_groups)?data.broadcast_groups:[];
      const groupMap=new Map((U.state.directory?.items||[]).map(item=>[String(item.id),item.name]));
      const broadcastLabels=broadcastIds.map(id=>{const name=groupMap.get(String(id));return name?name+'（'+id+'）':'群 '+id;});
      const show=()=>{
        selected=select.value;panel.replaceChildren();
        const r=data.entries.find(x=>x.year+'-'+x.rank===selected);if(!r)return;
        const act=op=>save({year:r.year,rank:r.rank,version:r.version||0,...op});
        const states={ready:'已生成',preview:'已合成（仅预览，未自动广播）',archived:'已归档',fetch:'抓取中',manual:'生成中',generate:data.auto?'等待生成':'等待开启自动生成',failed:'处理失败',config:data.has_api_key?'等待生成':'待上传底图（可用 Gemini 生成）'};
        panel.append(U.node('p',[states[r.state]||'尚未抓取',r.error,r.model,r.prompt_version].filter(Boolean).join(' · ')));
        const grid=U.node('div',undefined,'top20-grid');panel.append(grid);
        for(const [kind,title] of [['original','HLTV 官方图'],['fan','偷谱榜 · 娱乐二创']]){
          const box=U.node('div');grid.append(box);box.append(U.node('h3',title));
          if(!r[kind]){U.empty(box,'暂无图片');continue;}
          const img=U.node('img');img.alt=title;img.src='/api/workspace/'+path+'/'+r.year+'/'+r.rank+'/'+kind+'?v='+r.version;
          const link=U.node('a');link.href=img.src;link.target='_blank';link.rel='noopener';link.append(img);
          const cardActions=U.node('div',undefined,'control-actions');
          if(kind==='original'){
            const dl=U.node('a','下载原图','button button-quiet');dl.href=img.src+'&download=1';dl.setAttribute('download','');
            cardActions.append(
              safeButton('补发 HLTV 官方图',async()=>{if(confirm('将 '+r.player+' 的 HLTV 官方图发到 '+groupName+'？')){await act({action:'send',kind});say('已排队补发到本群：'+groupName+'。');}}),
              dl
            );
          }else{
            cardActions.append(
              safeButton('仅补发本群',async()=>{if(confirm('将 '+r.player+' 的偷谱榜仅发到 '+groupName+'？')){await act({action:'send',kind});say('已排队仅补发到本群：'+groupName+'。');}}),
              safeButton('推送给已订阅群（'+broadcastIds.length+' 群）',async()=>{
                if(!broadcastIds.length)throw new Error('当前没有已订阅且开启海报的群。');
                if(confirm('将 '+r.player+' 的偷谱榜推送到以下 '+broadcastIds.length+' 个群？\n'+broadcastLabels.join('\n'))){
                  const res=await act({action:'broadcast',kind});
                  say('已为 '+res.queued+' 个订阅群排队发送偷谱榜。');
                }
              },{disabled:!broadcastIds.length})
            );
          }
          box.append(link,cardActions);
        }
        if(r.original){
          const canCompose=r.info?.layout==='left65'&&Boolean(r.info?.alias?.trim())&&Boolean(r.info?.comment?.trim());
          const manualBox=U.node('div',undefined,'top20-manual');
          manualBox.append(U.node('h3','用 Gemini 订阅手动生成底图'));
          if(!canCompose){
            manualBox.append(U.node('p','当前官方图版式或文案信息暂不支持自动合成，已保留官方原图。','muted'));
          }else{
            manualBox.append(U.node('p','1. 下载上方 HLTV 官方原图；2. 复制下方提示词连同原图发给 Gemini 生成 1:1 无字底图；3. 上传生成的底图，系统将合成预览（不会自动群发）。','muted'));
            const promptBox=U.node('textarea',undefined,'workspace-input top20-prompt');
            promptBox.readOnly=true;promptBox.rows=4;promptBox.value=data.prompt||'';
            const copyBtn=safeButton('复制提示词',async()=>{
              try{await navigator.clipboard.writeText(promptBox.value);}
              catch{promptBox.focus();promptBox.select();document.execCommand?.('copy');}
              say('已复制提示词。');
            });
            const fileInput=U.node('input',undefined,'workspace-input');
            fileInput.type='file';fileInput.accept='image/png,image/jpeg,image/webp,image/avif';
            const uploadBtn=safeButton('上传底图并生成预览',async()=>{
              const file=fileInput.files?.[0];
              if(!file)throw new Error('请先选择要上传的底图图片。');
              if(file.size>12*1024*1024)throw new Error('图片不能超过 12 MiB。');
              await request('/api/workspace/'+path+'/'+r.year+'/'+r.rank+'/background?group='+Number(gid)+'&version='+(r.version||0),
                {method:'POST',headers:{'Content-Type':file.type||'application/octet-stream'},body:file,timeoutMs:60000});
              say('底图已合成预览（未自动广播）。请核对效果，满意后再编辑文案或选择发送范围。');
              await load();
            },{primary:true});
            manualBox.append(promptBox,copyBtn,fileInput,uploadBtn);
          }
          panel.append(manualBox);
        }
        if(r.fan){
          const alias=U.field(panel,'外号','alias',r.info.alias),comment=U.field(panel,'点评','comment',r.info.comment);
          alias.maxLength=10;comment.maxLength=40;
          panel.append(safeButton('保存并重新排版',async()=>{await act({action:'edit',alias:alias.value,comment:comment.value});say('文案已保存并重新排版。');}));
        }
        const actions=U.node('div',undefined,'control-actions');
        if(!r.original||data.has_api_key){
          actions.append(safeButton(r.original?'重新生图':'抓取官方图',async()=>{if(!r.original||confirm('重新生成将调用图片 API，继续？')){await act({action:'retry'});say(r.original?'已排队重新生图。':'已排队抓取官方图。');}}));
        }
        actions.append(safeButton('刷新状态',async()=>{await load();say('状态已刷新。');}));
        panel.append(actions);
      };
      select.onchange=show;show();
    }
    try{await load();}catch(e){say(e.message,true);}
  }
  async function subscriptions(data,gid,root,token){
    const s=data.subscriptions;
    const notices=U.card('Tibo 额度与新功能公告');notices.append(U.toggle('向本群推送 Tibo 公告',s.tibo,value=>U.job('ui.group.subscription',{group:gid,service:'tibo',enabled:value,...(value?{section:section.value}:{})},{label:'更新 Tibo 订阅'}),data.flags.tibo?'新订阅先建立基线；补发只发送本群尚未收到的当日公告。':'Tibo 总开关已关闭，订阅设置仍会保留。'));
    const section=U.select(notices,'本群 Tibo 公告板块','tibo_section',[['all','全部公告'],['reset','重置相关'],['product','GPT / Codex 动态']],s.tibo_section||'all');
    section.onchange=async()=>{
      if(!s.tibo)return;
      section.disabled=true;
      try{await U.job('ui.group.subscription',{group:gid,service:'tibo',enabled:true,section:section.value},{label:'更新 Tibo 板块'});}
      catch(error){section.value=s.tibo_section||'all';U.notice(error.message,true);}
      finally{section.disabled=false;}
    };
    notices.append(U.node('p','重置含自动重置和手动次数。其他额度调整、套餐和功能归入动态。闲聊不推送。','muted'));
    notices.append(U.button('只给本群补发今天公告',()=>U.job('ui.group.backfill',{group:gid},{label:'补发本群公告',confirm:'将北京时间今天符合条件的公告补发到「'+data.group.name+'」？其他群不会因此收到补发。'}),{disabled:!s.tibo}));root.append(notices);
    const steam=U.card('Steam 优惠推送');steam.append(U.toggle('订阅本群 Steam 通知',s.steam,value=>U.job('ui.group.subscription',{group:gid,service:'steam',enabled:value},{label:'更新 Steam 订阅'}),data.flags.steam?'自动通知发送到这个群。':'Steam 总开关已关闭。'));root.append(steam);
    const cs=U.card('赛事与战队关注');cs.append(U.toggle('加入默认赛事订阅群',s.default_cs,value=>U.job('ui.cs.defaults',{group:gid,enabled:value},{label:'更新默认订阅群'})));
    cs.append(U.toggle('关注年度 Top 20 推送',s.top20,value=>U.job('ui.cs.subscribe',{group:gid,kind:'top20',source:'top20',enabled:value},{label:'更新 Top 20 订阅'})));
    cs.append(U.button('Top 20 海报与偷谱榜',()=>posters(gid,data.group.name)));
    for(const entry of s.cs){const r=U.row(entry.name,entry.kind==='team'?'战队关注':'赛事关注');const a=U.node('a','查看来源');a.href=entry.url;a.target='_blank';a.rel='noopener noreferrer';r.main.append(a);r.actions.append(U.button('取消关注',()=>U.job('ui.cs.subscribe',{group:gid,kind:entry.kind,source:entry.source_id,enabled:false},{label:'取消本群关注'})));cs.append(r.element);}
    if(!s.cs.length)U.empty(cs,'当前还没有关注赛事或战队。');
    const controls=U.node('div',undefined,'control-actions');controls.append(U.button('从近期赛事选择',()=>eventPicker(gid)),U.button('从战队目录选择',()=>teamPicker(gid)),U.button('添加其他赛事或战队链接',()=>sourceDialog(gid)),U.button('查看本群赛程',()=>window.KurisuGlobalWorkspace.queryResult({kind:'hltv_schedule',group:gid},cs),{disabled:!s.cs.length}));cs.append(controls);root.append(cs);
  }
  async function eventPicker(gid){const d=U.dialog('选择要关注的赛事'),list=U.node('div'),info=U.node('p','','directory-state');d.body.append(info,list);let events=[];const checked=new Set();
    async function load(){const data=await U.api('events');events=data.items||[];list.replaceChildren();info.textContent=data.error||'更新时间：'+U.stamp(data.at);for(const event of events){const label=U.node('label',undefined,'workspace-row-select'),box=U.node('input');box.type='checkbox';box.value=event.id;box.checked=checked.has(event.id);box.onchange=()=>box.checked?checked.add(event.id):checked.delete(event.id);const content=U.node('div');content.append(U.node('strong',event.name),U.node('p',U.stamp(event.start_at),'muted'));label.append(box,content);list.append(label);}if(!events.length)U.empty(list,'还没有可用赛事目录，请点击刷新。');}
    d.footer.append(U.button('刷新赛事目录',async()=>{await U.job('ui.refresh',{kind:'events',force:true},{label:'刷新赛事目录',refresh:false});await load();}),U.button('关注已选赛事',async()=>{if(!checked.size){d.error.textContent='请勾选赛事。';return;}for(const id of checked)await U.job('ui.cs.subscribe',{group:gid,kind:'event',source:id,enabled:true},{label:'关注所选赛事',refresh:false});d.element.close();await U.reload();},{primary:true}));await load();
  }
  function sourceDialog(gid){const d=U.dialog('添加新的关注来源'),form=U.node('form',undefined,'workspace-form');const kind=U.select(form,'类型','kind',[['event','赛事'],['team','战队']],'event');const url=U.field(form,'HLTV 公开链接','url','','url');url.required=true;form.append(U.node('p','用于尚未出现在目录中的新来源。已有关注项目可直接在列表里取消。','muted'));const submit=U.node('button','添加关注','button button-primary');submit.type='submit';form.append(submit);form.onsubmit=async event=>{event.preventDefault();submit.disabled=true;try{await U.job('ui.cs.subscribe',{group:gid,kind:kind.value,source:url.value.trim(),enabled:true},{label:'添加本群关注',refresh:false});d.element.close();await U.reload();}catch(e){d.error.textContent=e.message;}finally{submit.disabled=false;}};d.body.append(form);}
  async function teamPicker(gid){const d=U.dialog('选择要关注的战队'),search=U.field(d.body,'搜索战队名称','search','','search'),list=U.node('div');d.body.append(list);const data=await U.api('cs-directory');if(!d.element.isConnected)return;
    function fill(){list.replaceChildren();for(const team of data.teams.filter(t=>t.name.toLowerCase().includes(search.value.trim().toLowerCase()))){const r=U.row(team.name);r.actions.append(U.button('关注战队',async()=>{await U.job('ui.cs.subscribe',{group:gid,kind:'team',source:team.id,enabled:true},{label:'关注战队',refresh:false});d.element.close();await U.reload();}));list.append(r.element);}if(!list.children.length)U.empty(list,'暂无匹配战队，可从新来源链接添加。');}search.oninput=fill;fill();}
  return {render,eventPicker};
})();
