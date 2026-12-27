"use strict";
window.KurisuDigest = (() => {
  const U = window.KurisuUI;

  function paragraph(text) {
    return U.node('p',text,'preview-text');
  }

  async function preview(key,token){
    const result = await U.api('agent/mail/'+key);
    if(!U.live(token))return;
    const dialog=U.dialog(result.subject||'邮件全文');
    dialog.body.append(U.node('p',result.sender+' · '+U.stamp(result.stamp),'muted'),paragraph(result.body));
    for(let i=0;i<result.images;i++){
      const image=U.node('img');
      image.alt='邮件图片 '+(i+1);
      image.loading='lazy';
      image.src='/api/workspace/agent/mail/'+key+'/image/'+i;
      image.width=240;
      dialog.body.append(image);
    }
    for(const warning of result.notes)dialog.body.append(U.node('p',warning,'muted'));
  }

  async function render(root,data,route,token){
    let offset=0;
    const mail=route.tab==='mail';
    const path=mail?'agent/mail':'agent/briefing';
    const settings=(name,value)=>change('agent/digest/settings',{[name]:value});
    async function change(url,body){
      await U.api(url,body);
      if(!U.live(token))return;
      U.notice('操作成功。');
      await reload();
    }

    function receipts(items){
      if(!items.length)return;
      const card=U.card('投递待核对','先在 QQ 中核对。已确认的部分不会自动重发。');
      for(const item of items){
        const part=item.phase==='detail'?'详情':item.phase.endsWith('brief')?'摘要':'全文入口';
        const status=item.status==='failed'?'发送失败':'回执不明';
        const row=U.row(item.title,part+' · '+status+' · '+U.stamp(item.created_at));
        const action=(key,desc)=>{if(confirm(desc))return change('agent/digest/delivery/'+item.id,{action:key,confirmed:true});};
        row.actions.append(U.button('已收到',()=>action('received','已在 QQ 收到这一部分？确认后会继续投递尚未发出的详情。')),
          U.button('未收到，补发',()=>action('retry','确认 QQ 未收到这一部分？补发可能产生重复消息。')));
        card.append(row.element);
      }
      root.append(card);
    }

    function reader(state){
      const card=U.card('Gmail 只读查询','只按你的要求查信，不修改邮件或开启自动转发。结果保留一小时，附件需单独选择。');
      const label={search:'搜索',open:'邮件',thread:'会话',attachment:'附件'};
      const status={queued:'等待查询',running:'正在查询',ready:'已就绪',failed:'查询失败'};
      card.append(U.toggle('允许主动查询 Gmail',state.enabled,v=>settings('mail_read',v)));
      root.append(card);
      if(!state.active){
        U.empty(card,state.enabled?'私人助手已暂停，暂时无法查询。':'主动查询已关闭。');return;
      }
      const show=async id=>{
        if(!U.live(token))return;
        const dlg=U.dialog('Gmail 只读查询');
        const live=()=>dlg.element.isConnected&&U.live(token);
        async function refresh(){
          if(!live())return;
          const msg=await U.api('agent/inbox/'+id);
          if(!live())return;
          const box=dlg.body;
          box.replaceChildren(U.node('p',status[msg.status]+' · 有效期至 '+U.stamp(msg.expires),'muted'));
          if(msg.status==='failed'){U.empty(box,msg.error);return;}
          if(msg.status!=='ready'){
            setTimeout(()=>refresh().catch(e=>{if(live())dlg.error.textContent=e.message;}),2500);return;
          }
          const follow=(kind,index)=>submit({kind,index,parent:id});
          if(msg.items){
            if(!msg.items.length)U.empty(box,'未找到匹配邮件。');
            msg.items.forEach((m,i)=>{
              const row=U.row(m.subject,m.sender+' · '+U.stamp(m.stamp));
              row.actions.append(U.button('阅读邮件',()=>follow('open',i)));
              if(msg.kind==='search')row.actions.append(U.button('查看会话',()=>follow('thread',i)));
              box.append(row.element);
            });
          }else if(msg.kind==='open'){
            box.append(U.node('h3',msg.subject),U.node('p',msg.sender+' · '+U.stamp(msg.stamp),'muted'),paragraph(msg.text));
            const a=U.link('在 Gmail 打开原文',msg.url);a.target='_blank';a.rel='noopener noreferrer';
            box.append(a);
            if(msg.truncated)box.append(U.node('p','此处为节选，完整内容请查看原文。','muted'));
            msg.files.forEach((file,i)=>{
              const row=U.row(file.name,Math.ceil(file.size/1024)+' KiB');
              row.actions.append(U.button('临时导入附件',()=>{
                if(confirm('将此附件导入知识库，保留 24 小时并按私人文件设置处理？'))return follow('attachment',i);
              },{disabled:!file.size||file.size>20*1024*1024}));
              box.append(row.element);
            });
          }else box.append(paragraph('已临时导入「'+msg.name+'」，请在知识库查看。'));
        }
        try{await refresh();}catch(e){if(live())dlg.error.textContent=e.message;}
      };
      const submit=async body=>{
        const result=await U.api('agent/inbox',{...body,nonce:crypto.randomUUID()});
        return show(result.id);
      };
      const form=U.node('div',undefined,'workspace-form');
      const q=U.field(form,'关键词或 Gmail 搜索条件','query');
      q.maxLength=300;q.required=true;
      form.append(U.button('搜索邮件',()=>{if(q.reportValidity())return submit({kind:'search',query:q.value.trim()});},{primary:true}));
      card.append(form);
      if(!state.recent.length)return;
      const history=U.node('details');
      history.append(U.node('summary','最近一小时的查询（'+state.recent.length+'）'));
      for(const msg of state.recent){
        const row=U.row(msg.query||label[msg.kind],U.stamp(msg.created)+' · '+status[msg.status]);
        row.actions.append(U.button('查看结果',()=>show(msg.id)));
        history.append(row.element);
      }
      card.append(history);
    }

    function mailbox(result){
      const card=U.card('邮件通知','普通 Gmail 和 Gemini Agent 独立控制。关闭内容整理仍保留原文投递。');
      card.append(U.toggle('整理邮件并提取待确认事项',result.mail_analysis,v=>settings('mail_analysis',v)),
        U.link('普通 Gmail · '+(result.ordinary?'已开启':'已关闭'),'#global/settings'),
        U.link('Gemini Agent · '+(result.gemini?'已开启':'已关闭'),'#global/gemini'));
      const drafts=U.card('提醒草稿','来源邮件只能提出建议，确认后才写入日程。截止时间为北京时间。');
      if(!result.drafts.length)U.empty(drafts,'没有待确认的邮件事项。');
      for(const d of result.drafts){
        const when=d.old_due?U.stamp(d.old_due)+' → '+U.stamp(d.due):U.stamp(d.due);
        const row=U.row(d.title,when+' · '+d.sender);
        row.main.append(U.node('p',d.subject,'muted'));
        if(d.evidence)row.main.append(paragraph('原文依据　'+d.evidence));
        else row.main.append(U.node('p','未定位到直接引文，请核实原邮件。','muted'));
        const update=d.reminder?'修改 #'+d.reminder:'创建提醒';
        const url='agent/mail/drafts/'+d.id;
        row.actions.append(U.button('查看原邮件',()=>preview(d.mail,token)),
          U.button(update,()=>{if(confirm(update+'「'+d.title+'」\n截止 '+when+'？'))return change(url,{action:'approve'});},{primary:true}));
        if(d.reminder)row.actions.append(U.button('另建提醒',()=>{
          if(confirm('保留原提醒，另建「'+d.title+'」\n截止 '+U.stamp(d.due)+'？'))return change(url,{action:'create'});
        }));
        row.actions.append(U.button('忽略',()=>change(url,{action:'reject'})));
        drafts.append(row.element);
      }
      root.append(card,drafts);
      receipts(result.attention);
      const inbox=U.card('最近的邮件','仅展示经过选定收信规则的邮件。');
      for(const msg of result.items){
        const row=U.row(msg.subject||'（无主题）',(msg.gemini?'Gemini Agent':'Gmail')+' · '+U.stamp(msg.stamp)+' · '+msg.sender);
        if(msg.summary)row.main.append(paragraph(msg.summary));
        row.actions.append(U.button('查看全文',()=>preview(msg.id,token)));
        inbox.append(row.element);
      }
      if(!result.items.length)U.empty(inbox,'暂无收录的邮件。');
      if(offset||result.more)inbox.append(U.button('上一页',()=>{offset-=30;return reload();},{disabled:!offset}),
        U.button('下一页',()=>{offset+=30;return reload();},{disabled:!result.more}));
      root.append(inbox);
    }

    function activity(result){
      const p=result.notices;
      const card=U.card('晚报与主动提醒','北京时间 21:00 有进展才发晚报。23:00 到早上 08:00 只发临近截止且需立即处理的新提醒。已订阅消息、邮件和 DDL 仍按原有规则投递。');
      for(const [name,label] of [['proactive','启用个人动态'],['evening','发送晚报'],['urgent','最后一小时提醒确认邮件待办'],['daytime','白天及时通知重要变化']]){
        card.append(U.toggle(label,p[name],v=>settings(name,v)));
      }
      const form=U.node('div',undefined,'workspace-form');
      const cap=U.field(form,'每日主动消息上限（不含临近截止和早晚报）','daily_limit',p.daily_limit,'number');
      cap.min=0;cap.max=20;cap.required=true;
      form.append(U.button('保存上限',()=>{if(cap.reportValidity())return settings('daily_limit',Number(cap.value));}));
      card.append(form);
      if(result.evening)card.append(paragraph(result.evening.text));
      const events=U.card('个人动态','忽略仅隐藏本次状态，不会修改原日程及任务。');
      const links={draft:'mail',mail:'mail',job:'agent/jobs',report:'agent/reports',service:'agent/perf',ddl:'reminders'};
      for(const e of result.events){
        const row=U.row(e.text,['紧急','重要','汇总','仅网页'][e.level]+' · '+U.stamp(e.at));
        row.actions.append(U.link('查看','#global/'+links[e.category]),
          U.button('忽略本次',()=>change('agent/digest/events/'+e.id+'/dismiss',{})));
        events.append(row.element);
      }
      if(!result.events.length)U.empty(events,p.proactive?'暂无新动态。':'已关闭个人动态。');
      root.append(card,events);
    }

    function briefing(result){
      const card=U.card('每日个人早报','北京时间 07:30 准备新闻，08:00 汇总待办。到点提醒始终独立受 DDL 开关控制。');
      card.append(U.toggle('每日早报',result.briefing,v=>settings('briefing',v)));
      if(!result.news_enabled)card.append(U.node('p','AI 日报已关闭，早报暂不发送。','muted'),U.link('管理 AI 日报','#global/settings'));
      card.append(U.link('管理日程与 DDL','#global/reminders'));
      root.append(card);
      receipts(result.attention);
      activity(result);
      const issue=result.latest;
      if(!issue){U.empty(card,'尚未生成个人早报。');return;}
      const detail=U.card(issue.title,'已确认送达 '+issue.receipts.length+' / 2');
      detail.append(paragraph(issue.brief));
      for(const part of issue.detail.split('\n\n'))detail.append(paragraph(part));
      if(result.news.length){
        const sources=U.node('details');
        sources.append(U.node('summary','完整新闻及参考来源'));
        for(const part of result.news)sources.append(paragraph(part));
        detail.append(sources);
      }
      root.append(detail);
    }
    let serial=0;
    async function reload(){
      const current=++serial;
      const [result,manual]=await Promise.all([U.api(path+(mail?'?offset='+offset:'')),mail?U.api('agent/inbox'):null]);
      if(!U.live(token)||current!==serial)return;
      root.replaceChildren();
      if(mail){reader(manual);mailbox(result);}else briefing(result);
      root.append(U.button('刷新',reload));
    }
    await reload();
  }
  return {render};
})();
