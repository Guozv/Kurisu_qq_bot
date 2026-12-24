"use strict";
window.KurisuGroupWorkspace=(()=>{
  const U=window.KurisuUI;
  async function render(data,route,token){
    const root=U.el('workspace-content');root.replaceChildren();const gid=route.group;
    if(!data.group.allowed){const c=U.card('这个群尚未授权','允许后，可以设置本群的接话、成员画像和订阅。');c.append(U.button('允许机器人使用此群',()=>U.job('ui.group.access',{group:gid,enabled:true},{label:'授权当前群'}),{primary:true}));root.append(c);return;}
    if(route.tab==='settings')settings(data,gid,root);
    else if(route.tab==='members')await members(data,gid,root,token);
    else if(route.tab==='member')await profile(data,gid,route.member,root,token);
    else if(route.tab==='subscriptions')await subscriptions(data,gid,root,token);
    else if(route.tab==='tasks')await window.KurisuGlobalWorkspace.tasks(gid,root,token);
    else if(route.tab==='stickers')await window.KurisuGlobalWorkspace.stickers(gid,root,token);
    else settings(data,gid,root);
  }
  function settings(data,gid,root){
    const scope=U.node('p','以下设置只作用于 '+data.group.name+'。全局总开关关闭时，本群设置会保留。','scope-notice');root.append(scope);
    const chat=U.card('聊天后端');
    chat.append(U.segments('本群使用', [['default','跟随全局'],['deepseek','DeepSeek'],['gpt','GPT']],data.backend.override,
      value=>U.job('ui.group.backend',{group:gid,backend:value},{label:'切换本群后端'}),
      '当前生效：'+(data.backend.effective==='gpt'?'GPT':'DeepSeek')+'；GPT 的具体模型由全局设置统一管理。'));
    chat.append(U.link('查看全局模型','#global/models','control-link'));root.append(chat);
    const auto=U.card('自动接话');
    auto.append(U.toggle('允许本群主动接话',data.autoreply.enabled,value=>U.job('ui.group.autoreply',{group:gid,changes:{enabled:value}},{label:'更新自动接话'}),
      !data.flags.chat?'全局聊天已关闭，当前不会接话。':!data.flags.autoreply?'全局自动接话已关闭，本群设置暂不生效。':'关闭后仍可通过 @ 机器人进行正常对话。'));
    auto.append(U.segments('接话积极度',[['low','低'],['normal','标准'],['high','高']],data.autoreply.level,value=>U.job('ui.group.autoreply',{group:gid,changes:{level:value}},{label:'更新接话档位'})));
    auto.append(U.stepper('两次自动回复之间至少间隔',data.autoreply.cooldown,data.limits.cooldown,value=>U.job('ui.group.autoreply',{group:gid,changes:{cooldown:value}},{label:'更新回复冷却'})));
    auto.append(U.stepper('接话判断间隔',data.autoreply.check_interval,data.limits.check_interval,value=>U.job('ui.group.autoreply',{group:gid,changes:{check_interval:value}},{label:'更新判断间隔'})));root.append(auto);
    const stickers=U.card('聊天配图','只给已经发出的闲聊回复配图，不增加接话次数。'),override=data.stickers.override;
    stickers.append(U.toggle('本群允许自动配图',override.enabled??true,value=>U.job('ui.group.stickers',{group:gid,enabled:value,level:override.level||'default'},{label:'更新本群配图'}),
      '当前生效：'+(data.stickers.effective.enabled&&data.flags.sticker?'开启':'关闭（请同时留意全局开关）')));
    stickers.append(U.segments('配图频率',[['default','跟随全局'],['restrained','克制'],['normal','适中'],['active','活跃']],override.level||'default',value=>U.job('ui.group.stickers',{group:gid,enabled:override.enabled??true,level:value},{label:'更新本群配图频率'})));root.append(stickers);
    const profiles=U.card('群友画像');profiles.append(U.toggle('在回复中使用本群画像',data.profiles.enabled,value=>U.job('ui.group.profiles',{group:gid,enabled:value},{label:'更新画像开关'})));
    profiles.append(U.toggle('自动学习本群新消息',data.profiles.learning,value=>U.job('ui.group.learning',{group:gid,enabled:value},{label:'更新画像学习'}),data.flags.group_profile_learning?'人工底稿保留，动态信息单独记录。':'全局画像学习已暂停。'));
    profiles.append(U.link('查看群成员与画像','#group/'+gid+'/members'));root.append(profiles);
    const danger=U.card('记忆与授权','清空记忆与移除授权会影响群资料，请核对目标。');danger.append(U.button('清空本群聊天与动态画像',()=>U.job('ui.group.reset',{group:gid},{label:'清空本群记忆',confirm:'清空「'+data.group.name+'」的聊天记忆、动态画像和图片缓存？人工底稿保留。'}),{danger:true}),U.node('p','移除授权会清理本群配置、画像、订阅和待发通知；暂停主动接话请使用上面的开关。','muted'),U.button('移除此群授权',()=>U.job('ui.group.access',{group:gid,enabled:false},{label:'移除群授权',confirm:'从允许名单移除「'+data.group.name+'」？该群配置、人工与动态画像、订阅和待发通知将被清理。'}),{danger:true}));danger.append(U.button('清空本群全部画像',()=>U.job('ui.group.clear_profiles',{group:gid},{label:'清空本群画像',confirm:'删除「'+data.group.name+'」所有人工底稿与动态画像，并关闭本群画像？聊天记忆仍保留。'}),{danger:true}));root.append(danger);
  }
  async function members(data,gid,root,token){
    const c=U.card('群成员','直接选择成员查看画像或设置权限，无需输入 QQ 号。'),toolbar=U.node('div',undefined,'workspace-toolbar'),search=U.node('input',undefined,'workspace-input');search.type='search';search.placeholder='搜索昵称、名片或别名';search.setAttribute('aria-label','搜索群成员');toolbar.append(search,U.button('刷新成员目录',async()=>{await U.job('ui.refresh',{kind:'members',group:gid},{label:'读取成员目录',refresh:false});await load();}));c.append(toolbar);const state=U.node('p','','directory-state'),list=U.node('div'),pages=U.node('div',undefined,'control-actions');c.append(state,list,pages);root.append(c);let offset=0,seq=0,timer=null,refreshed=false;
    async function load(){const requestId=++seq;const result=await U.api('groups/'+gid+'/members?query='+encodeURIComponent(search.value.trim())+'&offset='+offset);if(!U.live(token)||requestId!==seq)return;
      state.textContent=result.error||('共 '+result.total+' 位 · '+(result.stale?'包含缓存资料':'目录已更新')+' · '+U.stamp(result.at));list.replaceChildren();pages.replaceChildren();
      for(const member of result.items){const row=U.row(member.name,'QQ '+member.id+(member.kind==='bot'?' · 机器人':'')+(member.cached_profile?' · 已存资料':''));row.main.append(U.badge(member.has_profile?'已有画像':'尚未建画像',member.has_profile));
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
    root.append(U.link('返回成员列表','#group/'+gid+'/members'),U.button('刷新当前画像',async()=>{if(window.KurisuProfiles.canLeave())await window.KurisuProfiles.openMember(gid,uid,member);}));const host=U.mountExisting('console-profiles');host.classList.add('embedded-profiles');await window.KurisuProfiles.openMember(gid,uid,member);
  }
  async function posters(gid,groupName){
    const d=U.dialog('Top 20 海报 · '+groupName),path='top20-posters';
    let selected='';
    async function load(){
      const data=await U.api(path+'?group='+gid);
      if(!d.element.isConnected)return;
      d.body.replaceChildren();
      const save=async op=>{await U.api(path,{group:Number(gid),...op});await load();};
      d.body.append(U.toggle('本群接收海报',data.group,value=>save({action:'group',value})),
        U.toggle('全局 · 认可样张并自动生成偷谱榜',data.auto,value=>save({action:'auto',value})),
        U.node('p','官方图随文字播报。自动生成需独立图片 API 授权。手动补发仅发往本群。','muted'));
      if(!data.entries.length){U.empty(d.body,'尚无排名');return;}
      const select=U.select(d.body,'年度与选手','entry',data.entries.map(r=>[r.year+'-'+r.rank,r.year+'  #'+r.rank+'  '+r.player]),selected||data.entries[0].year+'-'+data.entries[0].rank);
      const panel=U.node('div');d.body.append(panel);
      const show=()=>{
        selected=select.value;panel.replaceChildren();
        const r=data.entries.find(x=>x.year+'-'+x.rank===selected);if(!r)return;
        const act=op=>save({year:r.year,rank:r.rank,version:r.version||0,...op});
        const states={ready:'已生成',fetch:'抓取中',manual:'生成中',generate:data.auto?'等待生成':'等待开启自动生成',failed:'处理失败',config:'待配置图片 API'};
        panel.append(U.node('p',[states[r.state]||'尚未抓取',r.error,r.model,r.prompt_version].filter(Boolean).join(' · ')));
        const grid=U.node('div',undefined,'top20-grid');panel.append(grid);
        for(const [kind,title] of [['original','HLTV 官方图'],['fan','偷谱榜 · 娱乐二创']]){
          const box=U.node('div');grid.append(box);box.append(U.node('h3',title));
          if(!r[kind]){U.empty(box,'暂无图片');continue;}
          const img=U.node('img');img.alt=title;img.src='/api/workspace/'+path+'/'+r.year+'/'+r.rank+'/'+kind+'?v='+r.version;
          const link=U.node('a');link.href=img.src;link.target='_blank';link.rel='noopener';link.append(img);
          box.append(link,U.button('补发'+title,async()=>{if(confirm('将 '+r.player+' 的'+title+'发到 '+groupName+'？')){await act({action:'send',kind});U.notice('已排队');}}));
        }
        if(r.fan){
          const alias=U.field(panel,'外号','alias',r.info.alias),comment=U.field(panel,'点评','comment',r.info.comment);
          alias.maxLength=10;comment.maxLength=40;
          panel.append(U.button('保存并重新排版',()=>act({action:'edit',alias:alias.value,comment:comment.value})));
        }
        panel.append(U.button(r.original?'重新生图':'抓取官方图',async()=>{if(!r.original||confirm('重新生成将调用图片 API，继续？'))await act({action:'retry'});}),
                     U.button('刷新状态',load));
      };
      select.onchange=show;show();
    }
    await load();
  }
  async function subscriptions(data,gid,root,token){
    const s=data.subscriptions;
    const notices=U.card('Tibo 额度与新功能公告');notices.append(U.toggle('向本群推送 Tibo 公告',s.tibo,value=>U.job('ui.group.subscription',{group:gid,service:'tibo',enabled:value},{label:'更新 Tibo 订阅'}),data.flags.tibo?'新订阅先建立基线；补发只发送本群尚未收到的当日公告。':'Tibo 总开关已关闭，订阅设置仍会保留。'));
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
