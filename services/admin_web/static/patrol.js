"use strict";
window.KurisuPatrol = (() => {
  const U=window.KurisuUI, {node, button, stamp, field, select, card, badge}=U;
  const modes={watch:'变化时通知',report:'每次发报告',remind:'定时提醒'};
  const kinds={web:'指定网页',search:'公开关键词',github:'GitHub',papers:'arXiv 论文',gmail:'Gmail',ddl:'个人 DDL',health:'服务健康',site:'登录网站'};
  const columns={notice:'教务通知',timetable:'个人课表',exam:'考试安排',grade:'成绩',credit:'学分'};
  const scopes={today:'执行当天',tomorrow:'执行次日',day_after:'执行后天',abnormal:'仅异常'};
  const events={release:'发行版',tag:'标签',commit:'仓库提交',major:'主版本',breaking:'不兼容更新',file:'文件提交',keyword:'发布关键词'};
  const states={running:'执行中',awaiting:'待确认',queued:'已排队',paused:'已暂停',done:'已完成',failed:'失败',cancelled:'已取消'};
  const actions={approve:'确认启动',run_now:'立即检查',pause:'暂停',resume:'恢复',cancel:'取消任务',retry:'重新执行'};
  const toPage=page=>'#global/agent/'+page;
  const link=(title,page)=>U.link(title,toPage(page));
  const group=()=>node('div',undefined,'control-actions');
  const note=(parent,text)=>parent.append(node('p',text,'muted'));
  const now=()=>Date.now()/1000;
  const local=seconds=>seconds?new Date((seconds+8*3600)*1000).toISOString().slice(0,16):'';
  const timestamp=value=>value?Date.parse(value+':00+08:00')/1000:0;
  const day=seconds=>local(seconds).slice(0,10);
  const list=()=>U.api('agent/patrol');

  // Interactive research and website checks may exceed the console's 20s timeout.
  async function post(action,body){
    const r=await request('/api/workspace/agent/patrol/'+action,{
      method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body),timeoutMs:305000
    });
    return r.json();
  }
  function check(parent,label,selected=false){
    const box=node('input'),wrap=node('label',undefined,'inline-check');
    box.type='checkbox';box.checked=selected;
    wrap.append(box,label);parent.append(wrap);
    return box;
  }
  function datetime(parent,label,name,seconds){
    const input=field(parent,label,name,local(seconds),'datetime-local');
    input.min=local(now());return input;
  }
  function sourceName(item,accounts){
    const target=item.kind==='site'?
      [accounts.find(a=>a.id===item.account)?.name,columns[item.target]].filter(Boolean).join(' · '):(scopes[item.target]||item.target);
    return [kinds[item.kind],target,item.event&&events[item.event],item.path,item.keyword].filter(Boolean).join(' · ');
  }
  function showTimes(parent,times=[]){
    if(!times.length)return;
    const list=node('ol',undefined,'patrol-times');
    for(const at of times.slice(0,5)){
      list.append(node('li',local(at).replace('T',' ')));
    }
    parent.append(node('strong','接下来的执行时间（北京）'),list);
  }
  function details(parent,info,accounts){
    const spec=info.spec;
    const panel=node('div',undefined,'patrol-rule');
    if(!info.id)panel.append(node('h3',spec.title));
    panel.append(badge(modes[spec.mode]),node('p',info.description.split('\n')[0]));
    if(spec.sources.length){
      const sources=node('ol');
      for(const item of spec.sources)sources.append(node('li',sourceName(item,accounts)));
      panel.append(sources);
    }
    if(spec.condition)note(panel,'筛选条件 · '+spec.condition);
    if(spec.mode==='watch')note(panel,spec.immediate?'变化时立即私聊，含夜间。':'仅相关变化私聊。夜间普通变化留到次日早上。');
    if(spec.schedule.until&&!info.description.includes(' 至 '))note(panel,'截止 · '+stamp(spec.schedule.until));
    showTimes(panel,info.times);
    if(info.estimate)note(panel,info.estimate);
    parent.append(panel);
  }

  function schedule(parent,s){
    const type=s.once?'once':s.minutes?'interval':s.monthdays?.length?'monthly':s.weekdays?.length?'weekly':'daily';
    const mode=select(parent,'重复方式','cadence',[
      ['once','指定日期，只执行一次'],['interval','固定间隔'],['daily','每天'],
      ['weekly','每周指定日'],['monthly','每月指定日期']
    ],type);
    const box=node('div',undefined,'workspace-form'),data={};
    parent.append(box);
    function choose(){
      box.replaceChildren();
      if(mode.value==='once'){
        data.once=datetime(box,'执行时间（北京时间）','once',s.once||now()+3600);
        return;
      }
      if(mode.value==='interval'){
        const m=data.minutes=field(box,'检查间隔（分钟）','minutes',s.minutes||30,'number');
        m.min='5';m.max='43200';
      }else{
        const weekly=mode.value==='weekly';
        if(weekly||mode.value==='monthly'){
          const days=node('div',undefined,'patrol-days'),values=weekly?s.weekdays:s.monthdays;
          note(box,weekly?'选择执行日，工作日为周一到周五。':'选择每月日期，月份缺少对应日期时跳过。');
          box.append(days);
          data.days=Array.from({length:weekly?7:31},(_,i)=>{
            const n=weekly?i:i+1;
            const checkbox=check(days,weekly?'周'+'一二三四五六日'[n]:n+' 日',values?.length?values.includes(n):i===0);
            checkbox.value=n;return checkbox;
          });
          if(weekly)box.append(button('选择工作日',()=>data.days.forEach((b,i)=>{b.checked=i<5;})));
        }
        const times=node('div',undefined,'patrol-clock');
        function addTime(initial){
          const row=node('div');
          field(row,'北京时间','time',initial,'time');
          row.append(button('移除时刻',()=>row.remove()));times.append(row);
        }
        (s.times?.length?s.times:['08:00']).forEach(addTime);
        box.append(times,button('增加时刻',()=>addTime('')));
      }
      data.until=datetime(box,'停止时间（可选，北京时间）','until',s.until);
    }
    mode.onchange=choose;choose();
    return ()=>{
      const result={once:0,minutes:0,times:[],weekdays:[],monthdays:[],until:0};
      if(mode.value==='once'){
        result.once=timestamp(data.once.value);
        if(!(result.once>now()))throw new Error('请选择未来的执行时间。');
        return result;
      }
      if(mode.value==='interval'){
        result.minutes=Number(data.minutes.value);
        if(!data.minutes.value||!data.minutes.checkValidity())throw new Error('请填写 5 至 43200 的整数分钟数。');
      }else{
        result.times=[...box.querySelectorAll('[name=time]')].map(i=>i.value).sort();
        if(!result.times.length||result.times.includes('')||new Set(result.times).size!==result.times.length){
          throw new Error('请设置执行时刻，并移除空白或重复的时刻。');
        }
        if(mode.value!=='daily'){
          const days=data.days.filter(b=>b.checked).map(b=>Number(b.value));
          if(!days.length)throw new Error('请至少选择一个执行日。');
          result[mode.value==='weekly'?'weekdays':'monthdays']=days;
        }
      }
      result.until=timestamp(data.until.value);
      return result;
    };
  }
  function sourceEditor(parent,accounts,sources){
    const rows=node('div',undefined,'patrol-sources');
    const add=button('增加来源',()=>append({kind:'web'}));
    const inputs=new Map();
    function refresh(){
      add.hidden=inputs.size>=5;
      [...inputs.keys()].forEach((row,i)=>{row.querySelector('legend').textContent='来源 '+(i+1);});
    }
    function append(item){
      if(inputs.size>=5)return;
      const row=node('fieldset',undefined,'workspace-form patrol-source');
      row.append(node('legend'));
      const kind=select(row,'来源类型','kind',Object.entries(kinds),item.kind);
      const fields=node('div',undefined,'workspace-form');
      row.append(fields,button('移除来源',()=>{row.remove();inputs.delete(row);refresh();}));
      function change(){
        fields.replaceChildren();
        const type=kind.value;
        const current=type===item.kind?item:{};
        const def={
          web:['公开网址','https://example.org/news'],search:['公开搜索词','例如 OpenAI 模型发布'],
          github:['公开仓库','组织名/仓库名'],papers:['论文关键词或编号','例如 Qwen'],
          gmail:['Gmail 搜索条件','例如 subject:选课']
        }[type];
        if(def){
          const target=field(fields,def[0],'target',current.target||'');
          target.placeholder=def[1];
          if(['web','papers','search'].includes(type))field(fields,'原文必须包含（可选）','keyword',current.keyword||'');
          if(type==='github'){
            const event=select(fields,'监控事件','event',Object.entries(events),current.event);
            const details=node('div');fields.append(details);
            event.onchange=()=>{
              details.replaceChildren();
              if(event.value==='file')field(details,'仓库内文件路径','path',current.path||'');
              if(event.value==='keyword'||current.keyword)field(details,'匹配关键词','keyword',current.keyword||'');
            };
            event.onchange();
          }
        }else if(type==='site'){
          const choices=accounts.filter(a=>a.status==='active'||!a.status);
          const account=select(fields,'网站账号','account',[['','请选择已授权账号'],...choices.map(a=>[a.id,a.name])],current.account);
          const sections=node('div');fields.append(sections);
          account.onchange=()=>{
            sections.replaceChildren();
            const target=choices.find(a=>a.id===account.value);
            if(target){
              const options=Object.entries(columns).filter(([id])=>target.targets?.includes(id));
              select(sections,'已授权栏目','target',[['','选择栏目'],...options],target.id===current.account?current.target:'');
            }
          };
          account.onchange();
          note(fields,'成绩和学分分别授权。试运行仅列课程名，查看具体分数或学分请在主人私聊发送「查成绩」或「查学分」。');
          if(!choices.length)note(fields,'暂无有效账号，请关闭表单后前往「网站与账号」登录。');
        }else if(type==='ddl'){
          const day=select(fields,'查询哪天的 DDL','',[
            ['','全部在办'],['today','执行当天'],['tomorrow','执行次日'],['day_after','执行后天'],['date','指定日期']
          ],current.target&&!scopes[current.target]?'date':current.target||'');
          const area=node('div');fields.append(area);
          day.onchange=()=>{
            area.replaceChildren();
            day.name=day.value==='date'?'':'target';
            if(day.value==='date')field(area,'查询日期（北京时间）','target',current.target||'','date').required=true;
          };
          day.onchange();
        }else{
          select(fields,'通知条件','target',[['','全部运行状态'],['abnormal','仅异常，不报恢复']],current.target||'');
          note(fields,'检查服务可用性、模型状态和队列积压。');
        }
      }
      kind.onchange=change;change();
      inputs.set(row,()=>{
        const source={kind:kind.value,target:''};
        for(const el of fields.querySelectorAll('[name]')){
          if(!el.checkValidity())throw new Error('请填写完整的查询条件。');
          if(el.name&&el.value.trim())source[el.name]=el.value.trim();
        }
        if((!source.target&&!['ddl','health'].includes(source.kind))||(source.kind==='site'&&!source.account))throw new Error('请补全来源，登录网站需要选择账号和栏目。');
        return source;
      });
      rows.append(row);refresh();
    }
    parent.append(rows,add);
    (sources?.length?sources:[{kind:'web'}]).forEach(append);
    return ()=>[...inputs.values()].map(get=>get());
  }

  function evidence(parent,result,choose,watch){
    if(result.decision)parent.append(node('h3',result.decision));
    parent.append(node('p',result.answer,'agent-body'));
    if(result.detail)note(parent,result.detail);
    if(result.skipped?.length){
      const panel=node('details');
      panel.append(node('summary','已过滤的项目和原因（最多 60 项）'));
      for(const item of result.skipped)note(panel,[item.source,item.title,item.reason].filter(Boolean).join(' · '));
      parent.append(panel);
    }
    for(const [i,item] of (result.sources||[]).entries()){
      if(!/^https?:\/\//i.test(item.url))continue;
      const row=U.row('['+(i+1)+'] '+item.title);
      const a=U.link(item.url,item.url,'control-link');
      a.target='_blank';a.rel='noopener noreferrer';
      row.main.append(a);
      note(row.main,'发布 '+(item.published||'未标注')+' · 核验 '+(item.checked||'本次查询'));
      if(choose)row.actions.append(button('追问这篇',()=>choose(item)));
      if(watch)row.actions.append(button('转为巡查',()=>watch(item)));
      parent.append(row.element);
    }
  }

  // A draft is local until the owner explicitly saves the last server preview.
  function edit(initial,accounts,live,job){
    const d=U.dialog(job?'修改任务 #'+job.id:'新建巡查与定时任务');
    d.element.classList.add('patrol-dialog');
    const form=node('div',undefined,'workspace-form');
    const status=node('div',undefined,'patrol-result');
    status.setAttribute('aria-live','polite');
    const m=select(form,'任务类型','mode',Object.entries(modes),initial.mode);
    const title=field(form,'任务目标或提醒内容','title',initial.title||'','textarea');
    title.placeholder='例如，检查选课安排，提醒我时间变化';title.maxLength=800;
    const sourceFields=node('div',undefined,'workspace-form');
    const condition=field(sourceFields,'关注条件（可选）','condition',initial.condition||'');
    condition.placeholder='例如，仅关注选课和补选';
    const sourceValues=sourceEditor(sourceFields,accounts,initial.sources);
    const immediate=check(sourceFields,'有变化时立即通知，含夜间',initial.immediate);
    m.onchange=()=>{
      sourceFields.hidden=m.value==='remind';
      immediate.parentElement.hidden=m.value!=='watch';
    };
    m.onchange();form.append(sourceFields);
    const clock=schedule(form,initial.schedule||{minutes:30});
    const cadence=form.querySelector('[name=cadence]');
    // A one-off has no previous snapshot to compare with.
    cadence.addEventListener('change',()=>{
      if(cadence.value==='once'&&m.value==='watch'){m.value='report';m.onchange();}
    });
    d.body.append(form,status);
    const get=()=>{
      if(m.value==='watch'&&cadence.value==='once')throw new Error('单次检查请选择「每次发报告」，变化巡查需要重复执行。');
      const spec={mode:m.value,title:title.value.trim(),sources:sourceFields.hidden?[]:sourceValues(),
        condition:sourceFields.hidden?'':condition.value.trim(),immediate:m.value==='watch'&&immediate.checked,schedule:clock()};
      if(!spec.title)throw new Error('请填写任务目标或提醒内容。');
      if(!sourceFields.hidden&&!spec.sources.length)throw new Error('请至少添加一个来源。');
      return spec;
    };
    const active=()=>live()&&d.element.open;
    let pending=false;
    const act=(title,fn,primary=false)=>button(title,async()=>{
      if(pending||!active())return;
      pending=true;d.error.textContent='';
      try{await fn();}
      catch(e){if(active()){d.error.textContent=e.message;d.error.scrollIntoView({block:'nearest'});}}
      finally{pending=false;}
    },{primary});
    const controls=()=>{
      form.hidden=false;status.replaceChildren();d.element.scrollTop=0;
      d.footer.replaceChildren(act('试运行',()=>preview(true)),act('预览规则',()=>preview(false),true));
    };
    async function preview(trial){
      const spec=get();
      if(trial&&spec.sources.some(x=>x.kind==='site'&&['grade','credit'].includes(x.target))&&
          !confirm('试运行将读取私人教务数据，仅展示课程名。确认读取？'))return;
      status.replaceChildren(node('p',trial?'正在读取并核验，试运行不发送 QQ，也不更新巡查基线。':'正在核对任务规则…','muted'));
      const body=JSON.stringify(spec);
      let result;
      try{result=await post(trial?'trial':'preview',{spec});}
      catch(e){status.replaceChildren();throw e;}
      if(!active())return;
      status.replaceChildren();
      if(body!==JSON.stringify(get()))throw new Error('内容已经修改，请重新预览。');
      if(trial){
        status.append(node('h3','检查来源 · 仅展示样例'));
        evidence(status,result);
      }else{
        form.hidden=true;
        details(status,result,accounts);
        const once=!!result.spec.schedule.once;
        note(status,job?'保存后旧版本停止执行，需要重新确认。':once?'保存后按指定时间执行一次。':'保存后还需确认启动，确认前不会自动执行。');
        const payload={request_id:crypto.randomUUID().replaceAll('-',''),spec:result.spec};
        if(job)Object.assign(payload,{id:job.id,version:job.version});
        d.footer.replaceChildren(act('返回修改',controls),act(job?'保存新版本':once?'预约执行':'保存并待确认',async()=>{
          const saved=await post('save',payload);
          if(!active())return;
          d.element.close();U.notice(saved.receipt);
          const route=toPage('patrol/'+saved.id);
          if(location.hash===route)await U.render();else location.hash=route;
        },true));
      }
      if(trial)status.scrollIntoView({block:'start'});
      else d.element.scrollTop=0;
    }
    controls();
  }

  function query(root,accounts,live){
    const box=card('网页查询','仅搜索公开信息。可直接提问，也可指定原文。需要登录时请前往「网站与账号」。');
    const form=node('div',undefined,'workspace-form'),result=node('div',undefined,'patrol-result');
    const question=field(form,'想了解什么？','question','','textarea');
    question.placeholder='例如，查一下 llama.cpp 最近发布的版本有哪些变化';
    const urls=field(form,'指定公开网址（可选，每行一个）','urls','','textarea');
    urls.placeholder='https://example.org/news';
    const submit=button('查询网页',async()=>{
      const q=question.value.trim(),targets=urls.value.trim().split(/\s+/).filter(Boolean);
      if(!q&&!targets.length)throw new Error('请输入问题或网址。');
      result.replaceChildren(node('p','正在查找和核对来源…','muted'));
      try{
        const data=await post('query',{question:q||'阅读并概括指定的原文',urls:targets});
        if(!live())return;
        result.replaceChildren(node('h3',q||'原文概括'));
        evidence(result,data,item=>{
          urls.value=item.url;question.value='';question.focus();question.placeholder='针对所选原文继续提问';
        },item=>edit({title:item.title||q,mode:'watch',sources:[{kind:'web',target:item.url}]},accounts,live));
      }catch(e){result.replaceChildren();throw e;}
    },{primary:true});
    result.setAttribute('aria-live','polite');
    form.append(submit);box.append(form,result);root.append(box);
  }

  function history(parent,jobs,deliveryOnly=false,single=false){
    const rows=jobs.flatMap(job=>(job.history||[]).map(h=>({...h,job})))
      .filter(h=>!deliveryOnly||h.delivery).sort((a,b)=>b.at-a.at);
    if(!rows.length)U.empty(parent,deliveryOnly?'还没有通知记录。':'还没有执行记录。');
    for(const r of rows){
      const item=U.row(r.job.title,stamp(r.at)+' · '+r.status);
      if(r.detail)note(item.main,r.detail);
      if(r.summary){
        const summary=node('details');
        summary.append(node('summary','查看本次结果'),node('p',r.summary,'agent-body'));
        item.main.append(summary);
      }
      if(r.delivery)item.main.append(badge(r.delivery,/已送达|已发送|已确认/.test(r.delivery),/核对|失败/.test(r.delivery)));
      if(r.phase==='detail')note(item.main,'合并转发全文');
      if(r.phase==='fallback')note(item.main,'全文转发失败，已改用管理页入口。');
      if(r.delivery_id){
        const resolve=async action=>{
          const message=action==='received'?'确认已经收到这条通知？':'请先核对 QQ。确定未收到，再补发这条通知。';
          if(!confirm(message))return;
          await U.api('agent/digest/delivery/'+r.delivery_id,{action,confirmed:true,status:r.delivery_status,attempts:r.attempts});
          item.element.closest('dialog')?.close();
          U.notice(action==='received'?'已确认送达。':'已加入发送队列。');
          await U.render();
        };
        item.actions.append(button('确认已收到',()=>resolve('received')),button('未收到，补发',()=>resolve('retry')));
      }
      if(single&&!r.delivery_id)item.actions.remove();
      if(!single)item.actions.append(link('任务详情','patrol/'+r.job.id));
      parent.append(item.element);
    }
  }

  function calendar(parent,jobs){
    const scopes={today:'执行当天',tomorrow:'执行次日',day_after:'执行后天',abnormal:'仅异常'};
  const events=jobs.filter(j=>j.state==='queued'||j.state==='running').flatMap(j=>
      (j.times?.length?j.times:j.next_at?[j.next_at]:[]).map(at=>({job:j,at}))).sort((a,b)=>a.at-b.at);
    const days=node('div',undefined,'patrol-week'),agenda=node('div');
    const start=now(),first=events.find(e=>e.at<start+7*86400)?.at;
    const chosen=first&&day(first)>=day(start)&&day(first)<day(start+7*86400)?day(first):day(start);
    function show(selected){
      for(const b of days.children)b.setAttribute('aria-pressed',String(b.dataset.day===selected));
      agenda.replaceChildren(node('h3',selected+' · 计划执行'));
      const matches=events.filter(e=>day(e.at)===selected);
      if(!matches.length)U.empty(agenda,'预览范围内，这天没有安排。');
      for(const {job,at} of matches){
        const row=U.row(local(at).slice(-5)+'   '+job.title,modes[job.spec.mode]);
        row.actions.append(link('查看任务','patrol/'+job.id));agenda.append(row.element);
      }
    }
    for(let i=0;i<7;i++){
      const at=start+i*86400,key=day(at);
      const b=node('button',undefined,'patrol-date');b.type='button';b.dataset.day=key;
      const count=events.filter(e=>day(e.at)===key).length;
      b.append(node('small',i?'周'+'日一二三四五六'[new Date(key).getUTCDay()]:'今天'),
        node('strong',key.slice(8)),node('small',count?count+' 次':'—'));
      b.onclick=()=>show(key);days.append(b);
    }
    show(chosen);parent.append(days,agenda);
  }

  async function render(root,route,live){
    const page=route.page;
    const {jobs,accounts=[],simulation=true}=await list();
    if(!live())return;
    root.classList.add('patrol');
    root.replaceChildren();
    if(page==='query')return query(root,accounts,live);
    const labels={patrol:'巡查中心',calendar:'定时任务',history:'执行记录',notifications:'通知中心'};
    const captions={
      patrol:'巡查首次记录现状，之后只推送相关变化。定时报告和提醒按约定时间发送。所有时间均为北京时间。',
      calendar:'未来七天，展示每项任务接下来的五次执行。均为北京时间。',
      history:'最近各轮检查的结果与投递状态，时间为北京时间。',
      notifications:'巡查与定时任务的通知记录。投递结果不明时请先核对 QQ。'
    };
    const top=card(labels[page],captions[page]);
    const toolbar=group();
    toolbar.append(button('刷新',()=>U.render()));
    root.append(top);
    if(page==='history'||page==='notifications'){
      top.append(toolbar);history(top,jobs,page==='notifications');return;
    }
    const draft=node('div',undefined,'workspace-form');top.append(draft);
    const text=field(draft,'用一句话创建任务','task','','textarea');
    text.placeholder='例如，每天 9 点和 17 点巡查本科生院，只提醒我选课通知';
    const pending=node('p','','muted');
    pending.setAttribute('aria-live','polite');
    toolbar.prepend(button('生成规则',async()=>{
      if(!text.value.trim())throw new Error('请写下你希望助手完成的任务，或直接使用表单。');
      pending.textContent='正在拟定规则，可能需要一两分钟…';
      try{
        const result=await post('preview',{text:text.value.trim()});
        if(live())edit(result.spec,accounts,live);
      }finally{pending.textContent='';}
    },{primary:true}),button('手动配置',()=>edit(page==='calendar'?{mode:'report',schedule:{times:['08:00']}}:{},accounts,live)));
    top.append(toolbar,pending);
    if(page==='calendar')calendar(top,jobs);
    const selected=jobs.find(j=>j.id===route.item);
    if(selected)root.replaceChildren(link('返回全部任务','patrol'));
    const shown=selected?[selected]:jobs;
    if(!shown.length)U.empty(top,'还没有巡查或定时任务。可在上方输入目标，或手动配置来源和时间。');
    for(const job of shown){
      const item=card(job.title);
      const last=job.history?.[0];
      const status=node('div',undefined,'patrol-summary');
      status.append(badge(states[job.state],['running','queued','done'].includes(job.state),job.state==='awaiting'||job.state==='failed'),
        node('span','#'+job.id+' · 版本 '+job.version));
      if(job.state==='queued')status.append(node('strong','下次 · '+stamp(job.next_at)));
      item.prepend(status);
      if(last)note(item,'最近执行 · '+stamp(last.at)+' · '+last.status);
      if(!selected&&job.state!=='awaiting')note(item,job.description.split('\n')[0]);
      for(const source of job.stats||[]){
        const summary=source.name+' · '+source.state+' · '+source.items+' 项，变化 '+source.changes+
          '，待处理 '+source.pending+(source.mail_more?'，有后续邮件页':'');
        note(item,summary+' · '+(source.baseline_at?'基线 '+stamp(source.baseline_at):'待完整建档'));
      }
      const desc=node('details');desc.open=!!selected||job.state==='awaiting';
      desc.append(node('summary','来源与执行规则'));details(desc,job,accounts);item.append(desc);
      const tools=group();
      const control=action=>button(actions[action],async()=>{
        if(action==='approve'&&!confirm('确认按此规则启动？\n'+job.title+'\n'+job.description))return;
        if(action==='cancel'&&!confirm('取消「'+job.title+'」并停止后续通知？'))return;
        const result=await U.api('agent/jobs/'+job.id,{version:job.version,action});
        if(live()){U.notice(result.receipt);await U.render();}
      },{primary:action==='approve',danger:action==='cancel'});
      const enabled={awaiting:['approve'],queued:job.spec.schedule.once?['pause']:['run_now','pause'],running:['pause'],paused:['resume'],failed:['retry']}[job.state];
      if(enabled){
        const inspect=async simulate=>{
          if(job.spec.sources.some(x=>x.kind==='site'&&['grade','credit'].includes(x.target))&&!confirm('确认读取本人的成绩或学分记录并在窗口中展示课程名？'))return;
          const d=U.dialog((simulate?'模拟本轮巡查':'检查来源')+' · '+job.title);
          note(d.body,'正在读取并核验。不会发送 QQ 或更新巡查基线。');
          try{
            const result=simulate?await post('simulate',{id:job.id,version:job.version}):await post('trial',{spec:job.spec});
            if(live()&&d.element.open){d.body.replaceChildren();evidence(d.body,result);}
          }catch(e){d.error.textContent=e.message;}
        };
        tools.append(...enabled.map(control),button('检查来源',()=>inspect(false)));
        if(job.state==='queued'&&simulation)tools.append(button('模拟本轮巡查',()=>inspect(true)));
        tools.append(button('修改',()=>edit(job.spec,accounts,live,job)),control('cancel'));
      }
      tools.append(button('查看变化',()=>{
        const d=U.dialog('执行记录 · '+job.title);
        history(d.body,[job],false,true);
      }));
      item.append(tools);
      if(selected){
        history(item,[job],false,true);
        item.tabIndex=-1;
      }
      root.append(item);
      if(selected)item.focus({preventScroll:true});
    }
  }
  return {render};
})();
