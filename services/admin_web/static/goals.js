"use strict";
window.KurisuGoals=(()=>{
  const U=window.KurisuUI, {node,card,button,badge,field}=U;
  const labels={ddl:'个人 DDL',health:'服务健康',site:'教务系统',gmail:'Gmail',web:'指定网页',search:'公开搜索',github:'GitHub',papers:'arXiv 论文',project:'私人项目资料'};
  const states={awaiting:'待确认',queued:'已排队',running:'执行中',paused:'已暂停',cancelled:'已取消',done:'已完成',expired:'已到期'};
  const actions={approve:'确认启动',pause:'暂停',resume:'恢复',check:'立即检查',complete:'结束',cancel:'取消目标'};
  const api=(path='',body)=>U.api('agent/goals'+path,body);
  const group=()=>node('div',undefined,'control-actions');
  const note=(p,text)=>p.append(node('p',text,'muted'));
  const now=()=>Date.now()/1000;
  const local=t=>new Date((t+8*3600)*1000).toISOString().slice(0,16);
  const stamp=t=>t?local(t).replace('T',' '):'尚未安排';
  const epoch=input=>Date.parse(input.value+'+08:00')/1000;
  function frequency(m){
    if(!m)return '—';
    if(!Number.isInteger(m))return '约每 '+Math.round(m)+' 分钟';
    return m%60?'每 '+m+' 分钟':m===60?'每小时':'每 '+m/60+' 小时';
  }
  const selection=goal=>goal?{id:goal.id,version:goal.version}:{};
  const url=id=>'#global/agent/goals'+(id?'/'+encodeURIComponent(id):'');

  const columns={notice:'教务通知',exam:'考试安排',timetable:'个人课表'};
  const accountName=(data,id)=>data.accounts.find(a=>a.id===id)?.name||'原教务账号 · '+id.slice(-5);
  function sourceLabel(data,s){
    if(s.kind==='site')return accountName(data,s.account)+' · '+columns[s.target];
    if(s.kind==='health')return s.target==='abnormal'?'服务健康 · 仅异常':'服务健康';
    const target=s.kind==='project'?data.projects.find(p=>String(p.id)===s.target)?.name||'原项目不可用':s.target;
    return [labels[s.kind],target,githubEvents[s.event],s.path,s.keyword].filter(Boolean).join(' · ');
  }
  function check(parent,text,chosen){
    const box=node('input'),wrap=node('label');
    box.type='checkbox';box.checked=chosen;wrap.append(box,text);parent.append(wrap);
    return box;
  }
  function scope(parent,spec,data){
    parent.append(node('h3','关联来源'));
    const list=node('ul');
    for(const source of spec.sources)list.append(node('li',sourceLabel(data,source)));
    for(const link of spec.links){
      const job=data.links.find(j=>j.id===link.id&&j.version===link.version);
      list.append(node('li','只读关联 · '+(job?.title||'#'+link.id)+' · 版本 '+link.version));
    }
    parent.append(list);
    note(parent,'完成条件 · '+spec.condition);
    note(parent,'北京时间 · '+stamp(spec.starts)+' 至 '+stamp(spec.ends));
    note(parent,'常规'+frequency(spec.normal_minutes)+'检查一次，距最近有效截止不足 48 小时改为'+frequency(spec.fast_minutes)+'检查一次。');
  }
  const githubEvents={release:'发行版',tag:'标签',commit:'仓库提交',major:'主版本',breaking:'不兼容更新',file:'仓库文件',keyword:'发布关键词'};
  function extraSource(fields,kind,initial,data){
    if(kind==='project'){
      const projects=data.projects.map(p=>[String(p.id),p.name]);
      const project=U.select(fields,'授权项目','target',[['','选择项目'],...projects],String(initial.target||''));
      project.required=true;
      const keyword=field(fields,'限定项目检索词','keyword',initial.keyword||'');
      keyword.required=true;
      if(!projects.length)note(fields,'暂无可用项目，请先在「项目工作区」添加项目资料。');
      return ()=>({kind,target:project.value,keyword:keyword.value.trim()});
    }
    const options={
      web:['公开网址','https://example.org/notice'],search:['公开搜索词','输入要关注的公开话题'],
      github:['公开仓库','组织名/仓库名'],papers:['论文检索词或 arXiv 编号','公开论文关键词']
    };
    const [title,hint]=options[kind];
    const target=field(fields,title,'target',initial.target||'');
    target.required=true;target.placeholder=hint;
    note(fields,'仅使用公开资料。请勿填写账号、登录凭据或私人信息。');
    const keyword=field(fields,'正文关键词','keyword',initial.keyword||'');
    if(kind==='github'){
      const event=U.select(fields,'监控事件','event',Object.entries(githubEvents),initial.event);
      const path=field(fields,'仓库内文件路径','path',initial.path||'');
      event.onchange=()=>{
        path.required=event.value==='file';path.parentElement.hidden=!path.required;
        keyword.required=event.value==='keyword';
      };
      event.onchange();
      return ()=>({kind,target:target.value.trim(),event:event.value,
        ...path.required?{path:path.value.trim()}:{},...keyword.value.trim()?{keyword:keyword.value.trim()}:{}});
    }
    return ()=>({kind,target:target.value.trim(),...keyword.value.trim()?{keyword:keyword.value.trim()}:{}});
  }
  function grants(form,data,spec,invalidate){
    const simple=node('div',undefined,'check-list'),rows=node('div',undefined,'workspace-form');
    const kinds=data.kinds.filter(k=>!['ddl','health'].includes(k));
    const selected=data.kinds.filter(k=>!kinds.includes(k)).map(kind=>{
      const box=check(simple,labels[kind],!!spec.sources?.some(s=>s.kind===kind));
      return {kind,box};
    });
    form.append(node('strong','允许读取的来源'),simple,rows);
    const health=selected.find(item=>item.kind==='health');
    let abnormal;
    if(health){
      abnormal=check(simple,'仅检查异常',!!spec.sources?.some(s=>s.kind==='health'&&s.target==='abnormal'));
      health.box.onchange=()=>{abnormal.parentElement.hidden=!health.box.checked;};
      health.box.onchange();
    }
    const read=new Map();
    function add(source={}){
      invalidate();
      if(read.size>=8)throw new Error('每个目标最多授权八个来源。');
      const row=node('fieldset',undefined,'workspace-form goal-source');
      const kind=U.select(row,'来源类型','kind',kinds.map(k=>[k,labels[k]]),source.kind);
      const fields=node('div',undefined,'workspace-form');
      row.append(fields,button('移除来源',()=>{row.remove();read.delete(row);invalidate();}));
      rows.append(row);
      function choose(initial={}){
        invalidate();
        fields.replaceChildren();
        if(kind.value==='site'){
          const accounts=data.accounts.filter(a=>a.status==='active'&&a.targets.some(t=>columns[t]));
          const choices=[['','选择账号'],...accounts.map(a=>[a.id,a.name])];
          const account=U.select(fields,'教务账号','account',choices,initial.account);
          const area=node('div');
          fields.append(area);
          if(!accounts.length)note(fields,'请先在「网站与账号」登录并授权教务通知、课表或考试安排。');
          let target;
          function change(value=''){
            area.replaceChildren();
            const allowed=accounts.find(a=>a.id===account.value)?.targets.filter(t=>columns[t])||[];
            target=U.select(area,'授权栏目','target',[['','选择栏目'],...allowed.map(t=>[t,columns[t]])],value);
            target.required=true;
          }
          account.onchange=()=>change();account.required=true;change(initial.target);
          read.set(row,()=>({kind:'site',account:account.value,target:target.value}));
        }else if(kind.value==='gmail'){
          const filter=field(fields,'Gmail 筛选条件','target',initial.target||'');
          filter.required=true;filter.maxLength=300;filter.placeholder='from:office@example.org subject:选课';
          note(fields,'仅在收件箱读取命中条件的正文。可填写主题关键词或 from:完整邮箱，组合条件须同时命中。附件另行确认。');
          read.set(row,()=>({kind:'gmail',target:filter.value.trim()}));
        }else read.set(row,extraSource(fields,kind.value,initial,data));
      }
      kind.onchange=()=>choose();choose(source);
    }
    if(kinds.length)form.append(button('增加来源',()=>add()));
    const links=[];
    if(data.links.length||spec.links?.length){
      const section=node('details'),list=node('div',undefined,'check-list');
      section.append(node('summary','关联已有独立任务（可选）'));
      note(section,'只读选中版本的授权结果。原任务仍按原设置执行。');
      for(const {id,version,title} of data.links){
        const chosen=spec.links?.some(j=>j.id===id&&j.version===version);
        links.push({id,version,box:check(list,title+' · 版本 '+version,!!chosen)});
      }
      if(spec.links?.some(v=>!links.some(j=>j.id===v.id&&j.version===v.version))){
        section.open=true;
        note(section,'部分旧关联已失效，请核对当前选项。');
      }
      section.append(list);form.append(section);
    }
    return {
      init:()=>spec.sources?.filter(s=>kinds.includes(s.kind)).forEach(add),
      inputs:()=>({
        sources:[...selected.filter(c=>c.box.checked).map(({kind})=>({kind,target:kind==='health'&&abnormal.checked?'abnormal':''})),...[...read.values()].map(get=>get())],
        links:links.filter(j=>j.box.checked).map(({id,version})=>({id,version}))
      })
    };
  }
  function editor(data,goal,refresh){
    const d=U.dialog(goal?'修改目标':'新建长期目标'),spec=goal?.spec||{};
    d.element.classList.add('goal-editor');
    const form=node('div',undefined,'workspace-form'),dates=node('div',undefined,'workspace-form goal-fields');
    const objective=field(form,'原始目标','objective',spec.objective||'','textarea');
    const condition=field(form,'完成条件','condition',spec.condition||'持续跟进至目标到期');
    const origin=now();
    const starts=field(dates,'开始时间（北京）','starts',local(goal?Math.max(origin,spec.starts):origin),'datetime-local');
    const ends=field(dates,'结束时间（北京）','ends',local(spec.ends||origin+30*86400),'datetime-local');
    const normal=field(dates,'常规间隔（分钟）','normal_minutes',spec.normal_minutes||360,'number');
    const fast=field(dates,'临近截止间隔（分钟）','fast_minutes',spec.fast_minutes||60,'number');
    for(const input of [objective,condition,starts,ends,normal,fast])input.required=true;
    for(const input of [normal,fast]){input.min='15';input.max='1440';}
    form.append(dates);
    const sources=grants(form,data,spec,invalidate);
    const preview=node('div');
    d.body.append(form,preview);
    let reviewed=null;
    function invalidate(){
      reviewed=null;preview.replaceChildren();save.hidden=true;d.error.textContent='';
    }
    function submit(name,callback,primary=false){
      return button(name,async()=>{
        d.error.textContent='';
        try{await callback();}catch(e){d.error.textContent=e.message;}
      },{primary});
    }
    const save=submit(goal?'保存新版本':'保存并待确认',async()=>{
      if(!reviewed)return;
      await api('/save',reviewed);
      d.element.close();await refresh();
    },true);
    sources.init();
    form.oninput=form.onchange=invalidate;
    save.hidden=true;
    d.footer.append(submit('预览规则',async()=>{
      invalidate();
      if([...form.querySelectorAll('input,textarea,select')].some(i=>!i.reportValidity()))return;
      const raw={objective:objective.value.trim(),condition:condition.value.trim(),starts:epoch(starts),ends:epoch(ends),
        normal_minutes:Number(normal.value),fast_minutes:Number(fast.value),
        ...sources.inputs()};
      if(!raw.sources.length||raw.sources.length>8)throw new Error('请选择一至八个来源。');
      const body={spec:raw,...selection(goal),request_id:crypto.randomUUID()};
      reviewed=body;
      const result=await api('/preview',{spec:raw});
      if(reviewed!==body||!d.element.open)return;
      const panel=card(result.spec.objective,'保存后仍需确认启动。');
      scope(panel,result.spec,data);preview.append(panel);save.hidden=false;
      save.scrollIntoView({block:'nearest'});
    }),save);
  }

  function summary(goal,data,refresh,detail){
    const panel=card(),head=node('div',undefined,'goal-head'),state=goal.state;
    const active=['queued','running'].includes(state),stopped=['expired','done','cancelled'].includes(state);
    const remaining=Math.max(0,Math.ceil((goal.spec.ends-now())/86400));
    head.append(node('h2',goal.spec.objective),badge(states[state],active,state==='awaiting'||state==='paused'));
    if(!stopped)head.append(node('small','剩余 '+remaining+' 天'));
    const stats=node('dl',undefined,'goal-stats');
    const items=[['下次巡查（北京）',stamp(goal.next_at)],['当前频率',frequency(goal.interval)],
      ['已执行',goal.runs+' 次'],['发现变化',goal.changes+' 项'],['待确认',goal.pending+' 项'],['本轮 GPT',goal.gpt+' / '+goal.gpt_limit+' 次']];
    for(const [label,value] of items){
      const cell=node('div');cell.append(node('dt',label),node('dd',value));stats.append(cell);
    }
    panel.append(head,stats);
    note(panel,'调整原因 · '+(goal.reason||'等待确认执行范围'));
    if(goal.progress)panel.append(node('p',goal.progress));
    if(detail||state==='awaiting')scope(panel,goal.spec,data);
    const bar=group();
    function add(action){
      const stop=['cancel','complete'].includes(action);
      bar.append(button(actions[action],async()=>{
        if(stop&&!confirm('确定'+actions[action]+'？后续巡查将停止，执行记录保留。'))return;
        const confirmed_unknown=action==='resume'&&!!goal.unknown;
        if(confirmed_unknown&&!confirm('上次请求结果不明。已人工核对并确认可以恢复？'))return;
        await api('/control',{...selection(goal),action,confirmed_unknown});
        await refresh();
        if(action==='check')U.notice('已安排立即检查。');
      },{primary:['approve','check'].includes(action),danger:action==='cancel',disabled:!data.enabled&&!stop&&action!=='pause'}));
    }
    if(!detail)bar.append(U.link('目标详情',url(goal.id)));
    if(detail||goal.pending)bar.append(U.link('查看证据',eventsUrl(goal.id)));
    if(state==='awaiting')add('approve');
    if(state==='queued')add('check');
    if(active)add('pause');
    if(state==='paused')add('resume');
    if(!stopped){
      bar.append(button('修改目标',()=>editor(data,goal,refresh),{disabled:!data.enabled||!!goal.unknown}));
      if(state!=='awaiting')add('complete');
      add('cancel');
    }
    panel.append(bar);
    return panel;
  }

  function duration(seconds){
    const mins=Math.floor(seconds/60),secs=seconds%60;
    return (mins?mins+' 分':'')+(secs||!mins?(mins?' ':'')+secs+' 秒':'');
  }
  function budget(goal){
    const list=node('dl',undefined,'goal-budget');
    const limits=[['GPT 请求',goal.gpt,goal.gpt_limit,'次'],['工具步骤',goal.tools,20,'步'],
      ['重新规划',goal.replans,3,'次'],['执行时间',goal.elapsed,1800,'秒']];
    for(const [label,used,max,unit] of limits){
      const item=node('div'),left=Math.max(0,max-Math.ceil(used||0));
      item.append(node('dt',label),node('dd',unit==='秒'?duration(left):left+' / '+max+' '+unit));
      if(!left)item.classList.add('exhausted');
      list.append(item);
    }
    return list;
  }

  function nextPlan(data,goal,runs){
    const panel=card('巡查计划','每天北京时间 08:00 检查进度，有新证据或待解决事项时再调整计划。');
    if(goal.next_plan)note(panel,goal.next_plan);
    const stopped=['expired','done','cancelled'].includes(goal.state);
    if(!stopped){
      panel.append(node('h3','本轮剩余预算'),budget(goal));
      note(panel,'主任务和子任务共用额度，每轮最长 30 分钟。暂停或重启后保留已用额度。');
    }
    panel.append(node('h3','来源状态'));
    for(const item of goal.sources){
      const row=U.row(sourceLabel(data,item));
      row.actions.append(badge(item.status||'尚未检查',false,!!item.failures));
      if(item.failures)note(row.main,'连续失败 '+item.failures+' 次');
      panel.append(row.element);
    }
    const actions=group();
    actions.append(button('查看执行过程',()=>{
      runs.focus({preventScroll:true});
      runs.scrollIntoView({block:'start'});
    }));
    if(!stopped){
      actions.append(button('模拟下一轮',async()=>{
        const result=await api('/simulate',selection(goal));
        if(!panel.isConnected)return;
        const d=U.dialog('模拟下一轮');
        note(d.body,'不修改目标、写入 DDL 或发送 QQ 消息。实际模型调用计入用量。');
        for(const [key,title] of [['tools','计划调用的工具'],['tasks','预计新建任务'],['notifications','可能产生的通知']]){
          d.body.append(node('h3',title));
          const list=node('ul');
          for(const text of result[key])list.append(node('li',text));
          if(!list.children.length)note(d.body,'暂无');
          else d.body.append(list);
        }
        d.body.append(node('strong','下次巡查（北京） · '+stamp(result.next_at)));
        note(d.body,result.reason);
      },{disabled:!data.enabled}));
    }
    panel.append(actions);
    return panel;
  }

  function followUps(goal,enabled,refresh){
    const panel=card('当前子任务'),groups=new Map(),past=node('details');
    panel.classList.add('goal-tasks');
    const active=t=>['pending','waiting','paused'].includes(t.state);
    const count=goal.tasks.filter(active).length;
    if(count)note(panel,'未完成 '+count+' / 20 项 · 沿用目标的来源、账号及有效期。');
    else U.empty(panel,'当前没有待跟进的子任务。');
    for(const task of goal.tasks){
      const key=task.event+'-'+task.version;
      if(!groups.has(key))groups.set(key,[]);
      groups.get(key).push(task);
    }
    for(const tasks of groups.values()){
      const first=tasks[0],event=goal.events.find(e=>e.id===first.event&&e.version===first.version);
      const block=node('article',undefined,'goal-followup');
      const updated=Math.max(...tasks.map(t=>t.updated));
      note(block,'事件版本 '+first.version+(first.due?' · 截止 '+stamp(first.due):'')+' · 更新于 '+stamp(updated));
      for(const task of tasks){
        const line=node('div',undefined,'goal-task');
        line.append(node('strong',task.title),badge(task.status,task.state==='done',task.state==='waiting'));
        block.append(line);
      }
      if(event){
        const drafts=goal.drafts.filter(d=>d.event===event.id&&d.version===event.version);
        const review=node('details'),caption=drafts.length?'核对草稿与证据':event.status==='conflict'?'核对来源分歧':'查看关联证据';
        review.append(node('summary',caption+' · '+event.evidence.length+' 条'));
        review.ontoggle=()=>{
          if(!review.open||review.children.length>1)return;
          const contents=ledger({...goal,events:[event],drafts},enabled,refresh);
          contents.querySelector('details').open=true;
          review.append(contents);
        };
        block.append(review);
      }
      (tasks.some(active)?panel:past).append(block);
    }
    if(past.children.length){
      past.prepend(node('summary','过往子任务 · '+past.querySelectorAll('.goal-task').length+' 项'));
      panel.append(past);
    }
    return panel;
  }

  function history(goal){
    const panel=card('执行过程','所有时间均为北京时间。');
    panel.tabIndex=-1;
    panel.classList.add('goal-history');
    const statuses={ok:'已完成',partial:'部分完成',paused:'已暂停',review:'早间核对'};
    for(const run of goal.history){
      const row=U.row('第 '+run.run+' 轮 · '+stamp(run.at)+' · '+(statuses[run.status]||run.status),run.detail);
      const requests=run.usage_recorded===0?'未记录':run.gpt+' 次';
      note(row.main,'工具 '+run.tools+' 步 · GPT '+requests+' · 重新规划 '+run.replans+' 次 · 用时 '+duration(Math.ceil(run.elapsed)));
      if(run.steps?.length){
        const details=node('details'),list=node('ol');
        for(const step of run.steps)list.append(node('li',step));
        details.append(node('summary','查看执行步骤 · '+run.steps.length+' 步'),list);
        row.main.append(details);
      }
      panel.append(row.element);
    }
    if(!goal.history.length)U.empty(panel,'尚无执行记录。');
    return panel;
  }

  const eventsUrl=id=>'#global/agent/events/'+encodeURIComponent(id);
  const statuses={verified:'已核验',conflict:'存在分歧',unclear:'待核实',cancelled:'已取消',historical:'历史证据'};
  function citation(parent,value){
    if(!/^https:\/\//i.test(value||''))return;
    const link=U.link('查看原文',value);
    link.target='_blank';link.rel='noopener noreferrer';
    parent.append(link);
  }
  function ledger(goal,enabled,refresh){
    const section=node('div',undefined,'goal-events');
    const disabled=!enabled||!['queued','running'].includes(goal.state);
    function decide(bar,name,path,fields,question){
      bar.append(button(name,async()=>{
        if(question&&!confirm(question))return;
        const result=await api(path,{...selection(goal),...fields});
        U.notice(result.receipt);await refresh();
      },{primary:name!=='忽略',disabled}));
    }
    if(goal.drafts.length){
      const drafts=card('私人 DDL 草稿','确认时会重新核对事件版本与原提醒。所有时间均为北京时间。');
      for(const d of goal.drafts){
        const edit=d.action==='edit',bar=group();
        const due=(edit?stamp(d.old_due)+' → ':'')+stamp(d.due);
        drafts.append(node('h3',d.title));
        note(drafts,'版本 '+d.version+' · '+due);
        decide(bar,edit?'确认修改':'确认新增','/decide',{draft_id:d.id,action:'confirm'},'确认写入私人 DDL？\n'+d.title+' · '+due);
        decide(bar,'忽略','/decide',{draft_id:d.id,action:'ignore'});
        citation(bar,d.url);drafts.append(bar);
      }
      section.append(drafts);
    }
    for(const e of goal.events){
      const panel=card(e.title),head=node('div',undefined,'goal-head');
      const status=statuses[e.status]||'待核验';
      head.append(badge(status,e.status==='verified',e.status==='conflict'),node('small','版本 '+e.version+' · 更新于 '+stamp(e.updated)));
      panel.append(head);
      note(panel,[e.kind,e.notice,e.term,e.course,e.batch,e.scope,e.reminder_id?'DDL #'+e.reminder_id:''].filter(Boolean).join(' · '));
      if(e.kind==='附件')note(panel,'邮件仅含附件。读取附件需要单独确认。');
      if(e.start)note(panel,'开始 · '+stamp(e.start));
      if(e.status==='conflict')note(panel,'请核对来源并选择可信的截止时间。核对后仍需单独确认私人 DDL。');
      else if(e.due)panel.append(node('strong',(e.status==='verified'?'截止':'原截止')+' · '+stamp(e.due)));
      const proof=node('details');
      proof.open=e.status==='conflict';
      proof.append(node('summary','查看证据 · '+e.evidence.length+' 条'));
      for(const item of e.evidence){
        const block=node('div',undefined,'goal-evidence'),bar=group();
        block.append(node('strong',(labels[item.kind]||item.kind)+' · '+item.title));
        note(block,'版本 '+item.version+' · '+(statuses[item.status]||'待核实')+' · '+(item.at?'发布于 '+stamp(item.at):item.date||'无发布日期'));
        if(item.due)note(block,'截止 · '+stamp(item.due));
        if(e.status==='conflict'&&item.status==='verified'&&item.due){
          decide(bar,'采纳此时间','/resolve',{event_id:e.id,event_version:e.version,evidence_id:item.id},'确认以此证据为准？\n'+item.title+' · '+stamp(item.due));
        }
        citation(bar,item.url);if(bar.children.length)block.append(bar);
        proof.append(block);
      }
      panel.append(proof);
      if(e.history.length){
        const changes=node('details');
        changes.append(node('summary','历史版本 · '+e.history.length+' 次变更'));
        for(const h of e.history)note(changes,'版本 '+h.version+' · '+statuses[h.status]+' · '+(h.due?stamp(h.due):'截止待定')+' · 更新于 '+stamp(h.updated));
        panel.append(changes);
      }
      section.append(panel);
    }
    if(!section.children.length)U.empty(section,'当前目标尚无事件和提醒草稿。');
    return section;
  }
  async function pending(root,live){
    const data=await api();
    if(!live())return;
    const panel=card('长期目标待确认');
    for(const g of data.goals){
      if(g.state!=='awaiting'&&!g.pending)continue;
      const row=U.row(g.spec.objective);
      if(g.state==='awaiting')row.actions.append(U.link('查看执行范围',url(g.id)));
      if(g.pending)row.actions.append(U.link('核对事件 · '+g.pending,eventsUrl(g.id)));
      panel.append(row.element);
    }
    if(!panel.querySelector('article'))return false;
    root.append(panel);return true;
  }

  async function render(root,route,live){
    const events=route.page==='events';
    let sequence=0;
    async function refresh(){
      if(!live())return;
      const current=++sequence;
      const data=await api();
      const selected=route.item?data.goals.find(g=>g.id===route.item):events&&(data.goals.find(g=>g.pending)||data.goals[0]);
      if(route.item&&!selected){
        if(!live()||sequence!==current)return;
        const missing=card('无法打开目标','此目标已不可用，请重新选择。');
        missing.append(U.link('全部目标',url()));
        root.replaceChildren(missing);return;
      }
      const detail=selected?await api('/'+encodeURIComponent(selected.id)):null;
      if(!live()||sequence!==current)return;
      if(events){
        const body=node('div',undefined,'goals'),intro=card('事件记录','按长期目标核对来源、截止时间和私人 DDL 草稿。所有时间均为北京时间。');
        body.append(intro);
        if(detail){
          const choices=data.goals.map(g=>[g.id,(g.pending?'待确认 '+g.pending+' · ':'')+g.spec.objective]);
          const select=U.select(intro,'选择目标','goal',choices,detail.id);
          select.onchange=()=>{location.hash=eventsUrl(select.value);};
          const bar=group();
          bar.append(U.link('目标详情',url(detail.id)),button('刷新',refresh));
          intro.append(bar);
          body.append(ledger(detail,data.enabled,refresh));
        }else U.empty(intro,'创建长期目标后，可在这里核对事件。');
        root.replaceChildren(body);return;
      }
      const intro=card(detail?'目标详情':'长期目标',data.enabled?'所有时间均为北京时间。到期自动停止。':'长期目标已关闭，自动巡查不会执行。');
      const bar=group();
      if(detail)bar.append(U.link('全部目标',url()));
      else bar.append(button('新建目标',()=>editor(data,null,refresh),{primary:true,disabled:!data.enabled}));
      bar.append(button('刷新',refresh));
      intro.append(bar);
      if(!detail)intro.append(U.toggle('长期目标',data.enabled,async enabled=>{
        if(!confirm(enabled?'启用长期目标功能？':'关闭后会暂停当前目标，重新开启后需逐个恢复。确定关闭？'))return;
        await api('/toggle',{enabled,revision:data.revision});await refresh();
      },'独立控制长期目标，原有巡查和定时任务保持原设置。'));
      const body=node('div',undefined,'goals');body.append(intro);
      if(detail){
        const runs=history(detail);
        body.append(summary(detail,data,refresh,true),followUps(detail,data.enabled,refresh),nextPlan(data,detail,runs),runs);
      }
      else{
        for(const goal of data.goals)body.append(summary(goal,data,refresh,false));
        if(!data.goals.length)U.empty(body,'还没有长期目标。新建目标后，预览并确认执行范围即可启动。');
      }
      root.replaceChildren(body);
    }
    await refresh();
  }
  return {render,pending};
})();
