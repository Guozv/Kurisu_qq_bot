"use strict";
window.KurisuAgent = (() => {
  const U=window.KurisuUI, stamp=U.stamp;
  const labels={research:'深度研究',read:'网页与 PDF',watch:'变化监控',github:'GitHub 项目',schedule:'定时研究'};
  const links={home:'今日概览',jobs:'任务中心',pending:'待我确认',monitor:'定时与监控',reports:'研究报告',usage:'模型用量',perf:'性能分析',tools:'工具与权限'};
  const sourceLabels={direct:'直接提问',auto:'自动接话',agent:'后台研究',monitor:'周期监控',briefing:'个人早报',mail:'邮件',maintenance:'记忆维护',runtime:'运行环境'};
  const stages={turn:'收信至处理结束',send:'QQ 投递',judge:'接话判断',gpt:'GPT',gpt_attempt:'GPT 请求次数',
    deepseek:'DeepSeek',qwen:'Qwen',prepare:'准备上下文',query:'候选读取与脱敏',encode:'向量编码',rank:'结果排序',recall:'记忆召回',
    planner:'GPT 规划',tool:'工具执行',fetch:'获取原文',queue:'会话排队',event_loop:'事件循环延迟（每 15 秒取峰值）',sqlite_wait:'数据库写锁',sqlite_tx:'写事务',route:'路由',memory:'记忆处理'};
  const actions={approve:'确认启动',pause:'暂停',resume:'恢复',cancel:'取消任务',retry:'重新执行',edit:'补充要求'};
  const api=(path,body)=>U.api('agent/'+path,body);
  const node=(tag,text,cls)=>U.node(tag,text,cls);
  const txt=(p,t)=>p.append(node('p',t,'muted'));
  const group=()=>node('div',undefined,'control-actions');
  function tile(parent,title,value){
    const box=node('div',undefined,'agent-tile');
    box.append(node('span',title),node('strong',String(value)));
    parent.append(box);
  }
  const link=(name,key)=>U.link(name,'#global/agent/'+key);
  function steps(d,result){
    const plan=result.workflow;
    if(plan){
      const summary=U.card(plan.outcome==='needs_input'?'需要补充信息':'本次委托',plan.objective);
      txt(summary,'授权工具 · '+plan.tools.join('、'));
      txt(summary,'验收要求 · '+plan.checks.join('、'));
      txt(summary,'GPT 请求预算 · 每轮 '+plan.budget+' 次，含重试');
      d.body.append(summary);
      const states={done:'已完成',unavailable:'未取得有效结果',running:'执行中',stopped:'已停止',failed:'失败'};
      for(const s of plan.steps){
        d.body.append(U.row(s.name,(states[s.status]||'待核对')+' · '+(s.ms/1000).toFixed(2)+' 秒').element);
      }
      if(!plan.steps.length)U.empty(d.body,'尚未完成第一步。');
      if(plan.result){
        const text=node('div',plan.result);
        text.style.whiteSpace='pre-wrap';text.style.overflowWrap='anywhere';
        d.body.append(node('h3','核验结果'),text);
      }
      if(result.error)txt(d.body,result.error);
      return;
    }
    const names={analyse:'技术分析',counter:'反方核查',draft:'GPT 分析并起草',review:'GPT 独立反证核验',document:'读取公开原文',github:'核对仓库更新',evaluate:'判断变化',report:'核验并生成报告',
      'report-check':'复查引用格式',search:'检索来源',source:'核验原文',notes:'整理材料'};
    if(result.branches?.length){
      const states={running:'执行中',done:'已完成',stopped:'已停止',unavailable:'未取得材料'};
      for(const b of result.branches)d.body.append(U.row(names[b.step.split('-')[0]]||b.step,'第 '+b.run+' 轮 · '+states[b.state]).element);
    }
    if(!result.steps.length) U.empty(d.body,'还没有已完成的步骤。');
    for(const item of result.steps) {
      const label=names[item.step]||names[item.step.split('-')[0]]||'处理材料';
      d.body.append(U.row(label,'第 '+item.run+' 轮 · '+stamp(item.at)).element);
    }
  }
  function describeJob(row){
    return [row.kind==='workflow'?'多步委托':labels[row.kind],row.label,'版本 '+row.version,row.schedule,
      row.state==='queued'?'下次运行 '+stamp(row.next_at):'',row.error].filter(Boolean).join(' · ');
  }
  async function render(root,data,route,token){
    const page=Object.hasOwn(links,route.page)?route.page:'home';
    const menu=node('nav',undefined,'agent-links');
    menu.setAttribute('aria-label','个人助手栏目');
    for(const [key,title] of Object.entries(links)) {
      const a=link(title,key);
      if(key===page)a.setAttribute('aria-current','page');
      menu.append(a);
    }
    const content=node('section',undefined,'agent-section');
    root.replaceChildren(menu,content);
    let seq=0,offset=0,days=7;
    const live=()=>U.live(token);
    function dialogButton(d,name,run){
      const b=U.button(name,async()=>{
        try{await run(); d.element.close();await refresh();}
        catch(e){d.error.textContent=e.message;}
      },{primary:true});
      d.footer.append(b);
    }
    function cadenceFields(parent,initial) {
      const labels=[['interval','间隔执行'],['daily','每天定时'],['work','工作日（周一至周五）'],['weekly','每周指定日']];
      const initialDays=initial.weekdays||[];
      const mode=U.select(parent,'检查方式','cadence',labels,initialDays.length?'weekly':initial.daily?'daily':'interval');
      const box=node('div');parent.append(box);
      mode.onchange=()=>{
        box.replaceChildren();
        if(mode.value==='interval'){
          const m=U.field(box,'间隔（分钟）','minutes',String(initial.minutes||30),'number');m.min='5';m.max='43200';
        }else{
          U.field(box,'北京时间','daily',initial.daily||'08:00','time');
          if(mode.value==='weekly'){
            const days=group();
            for(const [i,day] of [...'一二三四五六日'].entries()){
              const label=node('label','周'+day),input=node('input');input.type='checkbox';input.value=i;
              input.checked=initialDays.length?initialDays.includes(i):i===0;
              label.prepend(input);days.append(label);
            }
            box.append(days);
          }
        }
      };
      mode.onchange();
      return ()=>{
        const weekdays=mode.value==='work'?[0,1,2,3,4]:[...box.querySelectorAll('input[type=checkbox]:checked')].map(el=>Number(el.value));
        if(mode.value==='weekly'&&!weekdays.length)throw new Error('请至少选择一天。');
        return {daily:box.querySelector('[name=daily]')?.value||'', minutes:Number(box.querySelector('[name=minutes]')?.value||0),weekdays};
      };
    }
    async function change(job,action){
      if(action==='edit'){
        const d=U.dialog('修改要求 · #'+job.id), f=node('div',undefined,'workspace-form');
        const goal=U.field(f,'任务目标','goal',job.title,'textarea');
        const definition=job.definition;
        const term=definition.query?U.field(f,'公开搜索词','query',definition.query):null;
        const address=definition.url?U.field(f,'公开网址','url',definition.url):null;
        const more=definition.kind==='read'?U.field(f,'其他原文（可选，每行一条，最多四条）','additional',(definition.additional||[]).join('\n'),'textarea'):null;
        const cadence=definition.minutes||definition.daily?cadenceFields(f,definition):null;
        d.body.append(f);
        txt(d.body,'修改将停止旧版本，重新核对后再执行。');
        dialogButton(d,'保存新版本',async()=>{
          const changes={title:goal.value.trim()};
          if(term)changes.query=term.value.trim();
          if(address)changes.url=address.value.trim();
          if(more)changes.additional=more.value.trim().split(/\s+/).filter(Boolean);
          if(cadence)Object.assign(changes,cadence());
          await api('jobs/'+job.id,{action,version:job.version,changes});
        });
        return;
      }
      if (action==='cancel'&&!confirm('取消任务「'+job.title+'」并停止待发送的结果？'))return;
      if (action==='approve'&&!confirm('按以下规则执行？\n'+job.title+'\n'+job.schedule))return;
      const result=await api('jobs/'+job.id,{action,version:job.version});
      if(live()){U.notice(result.receipt);await refresh();}
    }
    function jobView(parent,job){
      const row=U.row(job.title,describeJob(job));
      txt(row.main,'#'+job.id+' · 更新于 '+stamp(job.updated));
      row.actions.append(U.button('查看步骤',async()=>{
        const item=await api('jobs/'+job.id);
        if(!live())return;
        const d=U.dialog(item.title);
        txt(d.body,describeJob(item));
        txt(d.body,'当前轮耗时 '+Math.floor(item.work)+' 秒 · 工具 '+item.tools+' 次 · 重试 '+item.attempts+' 次');
        txt(d.body,'最近执行轮 GPT 请求 '+item.requests+' 次（含重试）');
        steps(d,item);
      }));
      const buttons={awaiting:['approve','edit','cancel'],queued:['pause','edit','cancel'],running:['pause','edit','cancel'],
        paused:['resume','edit','cancel'],failed:['retry','edit','cancel']};
      for (const action of buttons[job.state]||[]){
        if(job.kind==='workflow'&&action==='edit')continue;
        row.actions.append(U.button(actions[action],async()=>{
          const fresh=action==='edit'?await api('jobs/'+job.id):job;
          if(live())await change(fresh,action);
        },{primary:action==='approve',danger:action==='cancel'}));
      }
      parent.append(row.element);
    }
    function makeJob(info){
      const d=U.dialog('新建任务');
      const form=node('div',undefined,'workspace-form');
      const kind=U.select(form,'任务类型','kind',Object.entries(labels),page==='monitor'?'github':'research');
      const goal=U.field(form,'任务目标','title','','textarea');
      goal.maxLength=800;
      const project=U.select(form,'归属项目','project',[['0','通用'],...info.projects.map(x=>[String(x.id),x.name])]);
      const details=node('div',undefined,'workspace-form');
      const key=crypto.randomUUID().replaceAll('-','');
      d.body.append(form,details);
      txt(d.body,'只填写可公开检索的关键词或公开网址。周期任务在你确认规则后启动。');
      let cadence;
      function fields(){
        details.replaceChildren();cadence=null;
        const k=kind.value;
        if(k==='github'){
          U.field(details,'仓库（组织名/项目名）','repo');
          U.select(details,'监控事件','event',[['release','发行版'],['tag','标签'],['major','主版本'],['breaking','不兼容更新'],['file','文件变化'],['keyword','关键词']]);
          U.field(details,'指定文件路径（仅文件变化）','path');
          U.field(details,'匹配关键词（仅关键词事件）','keyword');
        }else{
          U.field(details,'公开网址（阅读时必填）','url');
          if(k==='read')U.field(details,'其他原文（可选，每行一条，最多四条）','additional','','textarea');
          if(k!=='read')U.field(details,'公开搜索词（未指定网址时必填）','query');
          if(k==='watch')U.field(details,'关注关键词（可选）','keyword');
        }
        if(['schedule','watch','github'].includes(k)){
          cadence=cadenceFields(details,{daily:k==='schedule'?'08:00':''});
        }
      }
      fields();kind.onchange=fields;
      dialogButton(d,'创建任务',async()=>{
        const spec={title:goal.value.trim(),kind:kind.value};
        for(const el of details.querySelectorAll('input,select')){
          if(el.name&&el.name!=='cadence'&&el.value)spec[el.name]=el.name==='minutes'?Number(el.value):el.value.trim();
        }
        if(cadence)Object.assign(spec,cadence());
        if(spec.kind==='read')spec.additional=details.querySelector('textarea[name=additional]').value.trim().split(/\s+/).filter(Boolean);
        const result=await api('jobs',{spec,project:Number(project.value),request_id:key});
        U.notice(result.receipt);
      });
    }
    function reports(box,rows){
      if(!rows.length)U.empty(box,'还没有研究报告。');
      for (const report of rows){
        const row=U.row(report.title,stamp(report.created)+' · #'+report.id);
        row.actions.append(U.button('阅读全文',async()=>{
          const full=await api('reports/'+report.id);
          if(!live())return;
          const d=U.dialog(full.title);
          d.body.append(node('strong',full.summary),node('p',full.body,'agent-body'),node('h3','原文与核验时间'));
          for(const item of full.sources){
            if(!/^https?:\/\//.test(item.url))continue;
            const a=U.link(item.title,item.url);a.target='_blank';a.rel='noreferrer noopener';d.body.append(a);
            txt(d.body,'发布时间 '+(item.published||'未标注')+' · 核验 '+item.checked);
          }
        }),U.button('删除',async()=>{
          if(!confirm('删除此报告及关联的私人记忆？'))return;
          await api('reports/'+report.id+'/delete',{confirm:true});await refresh();
        },{danger:true}));
        box.append(row.element);
      }
    }
    function metrics(info){
      const top=U.card(page==='usage'?'后台 GPT 用量':'性能分析','样本以北京时间汇总。仅统计机器人实际观测到的请求与计时。');
      const range=group();
      for(const n of [1,7,30])range.append(U.button(n+' 天',async()=>{days=n;await refresh();},{primary:n===days}));
      top.append(range);
      if(page==='usage'){
        txt(top,'今日后台请求 '+info.requests+' 次 · 服务商未上报的 Token 用量显示为 —');
        const f=node('div',undefined,'workspace-form');
        const chosen=U.select(f,'复杂研究协作','team',[['on','自动并行'],['off','单模型']],info.team?.enabled?'on':'off');
        const maximum=U.field(f,'复杂研究每轮 GPT 请求上限（1–6）','team_limit',info.team?.limit||6,'number');
        maximum.min='1';maximum.max='6';
        f.append(U.button('保存研究设置',async()=>{await api('team',{enabled:chosen.value==='on',limit:Number(maximum.value)});U.notice('研究设置已保存。');await refresh();}));
        const warn=U.field(f,'每日提醒阈值','warn',info.limits.warn,'number');
        const cap=U.field(f,'后台请求硬上限（0 表示关闭）','limit',info.limits.limit,'number');
        const perRun=U.field(f,'每轮任务 GPT 请求上限（0 表示关闭）','per_run',info.limits.per_run||0,'number');
        top.append(f,U.button('保存额度设置',async()=>{
          await api('config',{warn:Number(warn.value),limit:Number(cap.value),per_run:Number(perRun.value)});U.notice('额度设置已保存。');await refresh();
        }));
      }else{
        const rt=info.runtime;
        txt(top,'运行模式 '+(rt.engine||'Python')+' · CPU '+(rt.cpu??'—')+'% · 常驻内存 '+(rt.rss??'—')+' MiB');
        top.append(U.link('群聊记忆与分流数据','#global/runtime'));
      }
      const rows=info.samples.filter(x=>page==='perf'||['gpt','gpt_attempt','qwen','deepseek'].includes(x.stage));
      if(!rows.length)U.empty(top,'暂时没有可用样本。');
      for(const x of rows){
        const item=U.row((sourceLabels[x.source]||x.source)+' · '+(stages[x.stage]||x.stage),x.count+' 次，失败 '+x.failures+' 次');
        if(page==='perf')txt(item.main,'耗时 P50 / P95 / P99 · '+[x.p50,x.p95,x.p99].join(' / ')+' ms');
        else if(x.stage!=='gpt_attempt')txt(item.main,'输入 / 输出 Token · '+(x.input??'—')+' / '+(x.output??'—')+'，首包 P95 '+(x.first??'—')+' ms');
        top.append(item.element);
      }
      content.append(top);
    }
    async function refresh(){
      const generation=++seq;
      if(page==='tools')return window.KurisuOwnerTools.render(content,live);
      if(page==='usage'||page==='perf'){
        const stats=await api('metrics?days='+days);
        if(!live()||seq!==generation)return;
        content.replaceChildren();metrics(stats);return;
      }
      const result=await api('overview?view='+page+'&offset='+offset);
      if(!live()||seq!==generation)return;
      content.replaceChildren();
      const intro=U.card(links[page],page==='home'?'私人任务、报告及待确认事项，仅主人可见。':'');
      const toolbar=group();
      toolbar.append(U.button('新建任务',()=>makeJob(result),{primary:true,disabled:!result.enabled}),U.button('刷新',refresh));
      if(page==='home'){
        const grid=node('div',undefined,'agent-grid');
        for(const [key,val] of [['今日及逾期待办',result.tasks],['执行中',result.counts.running||0],['待我确认',(result.counts.awaiting||0)+result.drafts],['已完成',result.counts.done||0]])tile(grid,key,val);
        intro.append(grid);
        toolbar.append(U.button(result.enabled?'暂停后台任务':'启用后台任务',async()=>{
          await api('config',{enabled:!result.enabled});await refresh();
        }));
        const shortcuts=group();
        for (const [id,label] of [['projects','项目工作区'],['reminders','日程与 DDL'],['briefing','通知与早晚报'],['quality','质量与反馈'],['mail','邮件中心'],['private-memory','项目与私人记忆'],['documents','私人知识库'],['reasoning','模型与推理']])shortcuts.append(U.link(label,'#global/'+id));
        intro.append(shortcuts);
      }
      if(page==='pending')toolbar.append(U.link('邮件提醒草稿 · '+result.drafts,'#global/mail'));
      intro.append(toolbar);content.append(intro);
      if(page==='home'&&window.KurisuProjectHub){
        const attention=node('div');
        content.append(attention);
        const total=await window.KurisuProjectHub.pending(attention,token);
        if(!live()||seq!==generation)return;
        if(Number.isInteger(total)){
          const count=intro.querySelectorAll('.agent-tile strong')[2];
          count.textContent=String(total);
          count.previousElementSibling.textContent='需要我处理';
        }
      }
      if(page==='reports')reports(intro,result.reports);
      else{
        if(!result.items.length)U.empty(intro,page==='pending'?'暂无待确认的个人任务。':'还没有任务。');
        for(const job of result.items)jobView(intro,job);
      }
      const more=page==='reports'?result.more_reports:result.more;
      if(offset||more){
        const bar=group();
        bar.append(U.button('上一页',async()=>{offset-=20;await refresh();},{disabled:!offset}),
          U.button('下一页',async()=>{offset+=20;await refresh();},{disabled:!more}));
        intro.append(bar);
      }
    }
    await refresh();
  }
  return {render};
})();
