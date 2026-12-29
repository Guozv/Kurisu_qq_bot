"use strict";
window.KurisuGoals=(()=>{
  const U=window.KurisuUI, {node,card,button,badge,field}=U;
  const labels={ddl:'个人 DDL',health:'服务健康'};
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

  function scope(parent,spec){
    parent.append(node('h3','关联来源'));
    note(parent,spec.sources.map(s=>labels[s.kind]).join(' · '));
    note(parent,'完成条件 · '+spec.condition);
    note(parent,'北京时间 · '+stamp(spec.starts)+' 至 '+stamp(spec.ends));
    note(parent,'常规'+frequency(spec.normal_minutes)+'检查一次，距最近有效截止不足 48 小时改为'+frequency(spec.fast_minutes)+'检查一次。');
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
    const sources=node('div',undefined,'check-list');
    const choices=data.kinds.map(kind=>{
      const wrap=node('label'),box=node('input');box.type='checkbox';
      box.checked=!!spec.sources?.some(s=>s.kind===kind);
      wrap.append(box,labels[kind]);sources.append(wrap);
      return {kind,box};
    });
    form.append(dates,node('strong','允许读取的来源'),sources);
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
    form.oninput=invalidate;
    save.hidden=true;
    d.footer.append(submit('预览规则',async()=>{
      invalidate();
      if([...form.querySelectorAll('input,textarea')].some(i=>!i.reportValidity()))return;
      const raw={objective:objective.value.trim(),condition:condition.value.trim(),starts:epoch(starts),ends:epoch(ends),
        normal_minutes:Number(normal.value),fast_minutes:Number(fast.value),
        sources:choices.filter(c=>c.box.checked).map(({kind})=>({kind,target:''})),links:[]};
      if(!raw.sources.length)throw new Error('请至少选中一个来源。');
      const body={spec:raw,...selection(goal),request_id:crypto.randomUUID()};
      reviewed=body;
      const result=await api('/preview',{spec:raw});
      if(reviewed!==body||!d.element.open)return;
      const panel=card(result.spec.objective,'保存后仍需确认启动。');
      scope(panel,result.spec);preview.append(panel);save.hidden=false;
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
      ['已执行',goal.runs+' 次'],['发现变化',goal.changes+' 项'],['待确认',goal.pending+' 项'],['本轮 GPT',goal.gpt+' / 6 次']];
    for(const [label,value] of items){
      const cell=node('div');cell.append(node('dt',label),node('dd',value));stats.append(cell);
    }
    panel.append(head,stats);
    note(panel,'调整原因 · '+(goal.reason||'等待确认执行范围'));
    if(goal.progress)panel.append(node('p',goal.progress));
    if(detail||state==='awaiting')scope(panel,goal.spec);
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
    if(state==='awaiting')add('approve');
    if(state==='queued')add('check');
    if(active)add('pause');
    if(state==='paused')add('resume');
    if(!stopped){
      bar.append(button('修改目标',()=>editor(data,goal,refresh)));
      if(state!=='awaiting')add('complete');
      add('cancel');
    }
    panel.append(bar);
    return panel;
  }

  function history(goal){
    const panel=card('执行过程','所有时间均为北京时间。');
    const statuses={ok:'已完成',partial:'部分完成',paused:'已暂停'};
    for(const run of goal.history){
      panel.append(U.row('第 '+run.run+' 轮 · '+stamp(run.at)+' · '+(statuses[run.status]||run.status),run.detail).element);
    }
    if(!goal.history.length)U.empty(panel,'尚无执行记录。');
    return panel;
  }

  async function render(root,route,live){
    let sequence=0;
    async function refresh(){
      if(!live())return;
      const current=++sequence;
      const data=await api();
      const detail=route.item&&data.goals.some(g=>g.id===route.item)?await api('/'+route.item):null;
      if(!live()||sequence!==current)return;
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
      if(detail)body.append(summary(detail,data,refresh,true),history(detail));
      else{
        for(const goal of data.goals)body.append(summary(goal,data,refresh,false));
        if(!data.goals.length)U.empty(body,'还没有长期目标。新建目标后，预览并确认执行范围即可启动。');
      }
      root.replaceChildren(body);
    }
    await refresh();
  }
  return {render};
})();
