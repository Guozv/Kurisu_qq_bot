"use strict";
window.KurisuAgent = (() => {
  const U=window.KurisuUI, stamp=U.stamp;
  const labels={research:'深度研究',read:'网页与 PDF',watch:'变化监控',github:'GitHub 项目',schedule:'定时研究'};
  const links=window.KurisuSections.links;
  const sourceLabels={legacy:'历史记录',private:'主人私聊',direct:'直接提问',auto:'自动接话',agent:'后台研究',monitor:'周期监控',briefing:'个人早报',mail:'邮件',maintenance:'记忆维护',runtime:'运行环境'};
  const stages={turn:'收信至处理结束',send:'QQ 投递',judge:'接话判断',gpt:'GPT 传输尝试',gpt_call:'GPT 模型调用',gpt_attempt:'GPT 请求预留',
    deepseek:'DeepSeek',qwen:'Qwen',prepare:'准备上下文',query:'候选读取与脱敏',encode:'向量编码',rank:'结果排序',recall:'记忆召回',
    connect_retry:'握手重连',planner:'GPT 规划',tool:'工具执行',fetch:'获取原文',queue:'会话排队',event_loop:'事件循环延迟（每 15 秒取峰值）',sqlite_wait:'数据库写锁',sqlite_tx:'写事务',route:'路由',memory:'记忆处理'};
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
  const outcomes={ok:'符合要求',incomplete:'有遗漏',wrong_scope:'选错资料',incorrect:'结论错误',delivery:'投递问题',undo:'撤销评价'};
  const delivery={none:'未投递',pending:'等待投递',sending:'投递中',sent:'QQ 已确认',uncertain:'请核对 QQ',failed:'投递失败',cancelled:'投递已取消',expired:'已过期'};
  const failures={connect:'网络连接中断',rate_limit:'暂时限流',auth:'授权不可用',quota:'额度不足',
    certificate:'证书校验失败',provider:'服务暂不可用',timeout:'响应超时，结果待核实',unknown:'响应中断，结果待核实'};
  function connectionHealth(parent,health){
    if(!health)return;
    const grid=node('div',undefined,'agent-grid');
    parent.append(node('h3','GPT 连接健康'));
    txt(parent,'按独立请求的最终结果统计。握手重试单独计数，不重复算作请求失败。');
    tile(grid,'请求成功率',health.success_rate==null?'—':health.success_rate+'%');
    tile(grid,'成功 / 总请求',health.successes+' / '+health.requests);
    tile(grid,'握手重试',health.connect_retries+' 次');
    tile(grid,'首包 P95',health.first_ms_p95==null?'—':health.first_ms_p95+' ms');
    parent.append(grid);
    if(health.latest_error){
      txt(parent,'最近一次异常 · '+(failures[health.latest_error]||'待核实')+' · '+stamp(health.latest_error_at));
    }
    for(const entry of health.by_source){
      parent.append(U.row(sourceLabels[entry.source]||'其他来源','请求 '+entry.requests+' 次 · 成功 '+entry.successes+' 次 · 失败 '+entry.failures+' 次').element);
    }
  }
  function timingChart(parent,samples){
    const categories=[
      ['模型调用',['gpt_call','gpt','qwen','deepseek']],['会话排队',['queue']],
      ['数据库写锁等待',['sqlite_wait']],['数据库写事务',['sqlite_tx']],
      ['工具执行',['tool']],['QQ 投递',['send']]
    ];
    const box=node('section',undefined,'agent-timings'),controls=node('div',undefined,'workspace-toolbar');
    const chart=node('div');
    chart.setAttribute('aria-live','polite');
    const available=samples.filter(x=>categories.some(([,keys])=>keys.includes(x.stage)));
    const sources=[...new Set(available.map(x=>x.source))];
    const source=U.select(controls,'对比来源','timing-source',[['','全部来源'],...sources.map(id=>[id,sourceLabels[id]||'其他来源'])]);
    const metric=U.select(controls,'耗时分位','timing-rank',[['p50','P50 · 中位数'],['p95','P95'],['p99','P99']],'p95');
    box.append(node('h3','关键环节耗时对比'),controls,chart);
    txt(box,'每行展示所选分位耗时最高的一组，并标注来源和样本数。各环节可能重叠，耗时不能直接相加。');
    txt(box,'成功且不足 100 毫秒的数据库操作按分钟汇总，通常每 15 秒更新。慢请求和失败保留明细。');
    function draw(){
      const key=metric.value;
      const rows=available.filter(x=>(!source.value||x.source===source.value)&&x[key]!=null);
      const series=categories.map(([label,keys])=>{
        const entries=rows.filter(x=>keys.includes(x.stage));
        // GPT calls include retries. Use transport attempts only for older producers.
        const candidates=entries.filter(x=>x.stage!=='gpt'||!entries.some(y=>y.source===x.source&&y.stage==='gpt_call'));
        return [label,candidates.sort((a,b)=>b[key]-a[key]||b.count-a.count)[0]];
      });
      const peak=Math.max(0.1,...series.map(([,x])=>x?.[key]??0));
      chart.replaceChildren();
      txt(chart,key.toUpperCase()+' 表示 '+key.slice(1)+'% 的样本耗时不超过所示值。横条长度相对于本次对比的最大值。');
      for(const [label,x] of series){
        const line=node('div',undefined,'agent-timing');
        const ms=x?.[key];
        line.append(node('strong',label),node('strong',ms==null?'—':ms+' ms'));
        if(x){
          const bar=node('progress');
          bar.max=peak;bar.value=ms;
          bar.setAttribute('aria-label',label+' '+key.toUpperCase());
          const detail=[sourceLabels[x.source]||'其他来源'];
          if(label==='模型调用')detail.push(stages[x.stage]);
          detail.push(x.count+' 次','失败 '+x.failures+' 次');
          if(x.slow!=null)detail.push('≥100 ms '+x.slow+' 次');
          line.append(bar,node('small',detail.join(' · '),'muted'));
        }
        chart.append(line);
      }
    }
    source.onchange=metric.onchange=draw;draw();parent.append(box);
  }
  function feedback(d,kind,ref){
    const area=U.card('这次执行符合要求吗？','只记录评价类别，不保存问题和文件正文。');
    const choices=group();
    for(const [choice,title] of Object.entries(outcomes))choices.append(U.button(title,async()=>{
      await api('feedback',{kind,ref,choice});
      area.replaceChildren(node('strong',choice==='undo'?'已撤销评价':'已记录 · '+title),choices);
    }));
    area.append(choices);d.body.append(area);
  }
  function pdfHistory(parent,items){
    if(!items?.length)return;
    const card=U.card('近期 PDF 摘选','只展示仍可访问的文件，选择「查看核验」核对原件页码和 QQ 投递状态。');
    const tools={inspect_document:'检查文档',get_document_outline:'读取目录',read_document_pages:'阅读指定页',
      find_document_sections:'定位章节',search_document:'换词检索',render_document_page:'查看页面',
      extract_pdf_pages:'核对选取范围',verify_artifact:'复制并重新打开 PDF，校验页序、排版与文字'};
    for(const f of items){
      const status=delivery[f.status]||'待核对';
      const row=U.row(f.name,'原件 #'+f.source+' · 第 '+f.pages+' 页 · '+f.count+' 页');
      row.actions.append(U.badge(status,f.status==='sent'),U.button('查看核验',async()=>{
        const d=U.dialog('PDF 摘选记录');
        const header=U.card(f.name,'原件 #'+f.source+' · 原始页码 '+f.pages+' · 共 '+f.count+' 页');
        if(f.total)txt(header,'原件共 '+f.total+' 页'+(f.toc.length?' · 目录位于 '+f.toc.join('、')+' 页':''));
        if(f.requests!==null)txt(header,'GPT 请求 '+f.requests+' 次 · 调整 '+f.retries+' 次 · 处理耗时 '+(f.duration/1000).toFixed(2)+' 秒');
        d.body.append(header);
        for(const step of f.tools)d.body.append(U.row(tools[step.name]||'检查资料',(step.ok?'已完成':'待纠正')+' · '+step.ms+' ms').element);
        d.body.append(U.row('QQ 私聊投递',status+' · 已尝试 '+f.attempts+' 次').element);
        txt(d.body,'下载有效期至 '+stamp(f.expires));
        if(['uncertain','failed'].includes(f.status)){
          const retry=U.button('核对后补发',async()=>{
            if(!confirm('请先检查 QQ。确认没有收到并重新发送一次？'))return;
            await api('exports/'+f.id+'/retry',{confirmed_missing:true,attempts:f.attempts});
            retry.remove();
            txt(d.body,'已重新加入投递队列，请刷新查看状态。');
          });
          d.body.append(retry);
        }
        feedback(d,'pdf',f.id);
      }),link('下载与管理','tools'));
      card.append(row.element);
    }
    parent.append(card);
  }
  function steps(d,result){
    const plan=result.workflow;
    if(plan){
      const summary=U.card(plan.outcome==='needs_input'?'需要补充信息':'本次委托',plan.objective);
      if(plan.due)txt(summary,'预约执行 · '+stamp(plan.due)+'（北京时间）');
      if(plan.data_date)txt(summary,'任务参考日期 · '+plan.data_date);
      txt(summary,'授权工具 · '+plan.tools.join('、'));
      if(plan.expected_files?.length)txt(summary,'交付文件 · '+plan.expected_files.join('、')+'（QQ 与临时下载）');
      for(const goal of plan.goals||[]){
        const status={done:'已核实',missing:'仍缺证据',pending:'待执行'};
        const row=U.row(goal.title);
        row.actions.append(U.badge(status[goal.status]||'待核对',goal.status==='done',goal.status==='missing'));
        for(const key of goal.depends_on||[]){
          const prereq=plan.goals.find(x=>x.tool===key);
          if(prereq)txt(row.main,'依赖 · '+prereq.title);
        }
        for(const source of goal.evidence||[]){
          const desc=[source.title,source.date,source.version].filter(Boolean).join(' · ');
          if(/^https?:\/\//i.test(source.url||'')){
            const a=U.link(desc||'核验来源',source.url);
            a.target='_blank';a.rel='noopener noreferrer';row.main.append(a);
          }else if(desc)txt(row.main,desc);
        }
        summary.append(row.element);
      }
      txt(summary,'验收要求 · '+plan.checks.join('、'));
      txt(summary,'GPT 请求预算 · 每轮 '+plan.budget+' 次，含重试');
      txt(summary,'本轮剩余 '+Math.max(0,plan.budget-result.requests)+' 次，恢复执行沿用已用额度。');
      d.body.append(summary);
      if(plan.reading){
        const sources=U.card('关联资料');
        for(const name of plan.reading.files)txt(sources,name);
        const receipt=plan.reading.delivery;
        for(const [part,title] of [['progress','阶段性通知'],['final','最终结果']]){
          const state=receipt[part],row=U.row(title);
          row.actions.append(U.badge(delivery[state]||'待核对',state==='sent',['uncertain','failed'].includes(state)));
          sources.append(row.element);
        }
        if(Object.values(receipt).includes('uncertain'))txt(sources,'QQ 回执尚未确认。请到私聊核对，系统不会自动补发。');
        d.body.append(sources);
      }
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
      if(result.state==='paused'&&result.requests>=plan.budget)txt(d.body,'本轮 '+plan.budget+' 次请求已用完，恢复不会清零。请缩小范围重新委托。');
      feedback(d,'workflow',result.id);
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
    const stage=row.recovery?(row.state==='paused'?'已暂停，等待手动恢复':'等待自动恢复'):row.label;
    return [row.kind==='workflow'?'多步委托':row.kind==='patrol'?'自动任务':labels[row.kind],stage,'版本 '+row.version,row.schedule,
      row.state==='queued'?(row.recovery?'下次尝试 ':'下次运行 ')+stamp(row.next_at):'',row.error].filter(Boolean).join(' · ');
  }
  async function render(root,data,route,token){
    const page=Object.hasOwn(links,route.page)?route.page:'home';
    const content=node('section',undefined,'agent-section');
    root.replaceChildren(content);
    let seq=0,offset=0,days=7,recovering=false;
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
      const patch={action,version:job.version};
      if(['resume','retry'].includes(action)&&['uncertain','interrupted'].includes(job.recovery)){
        if(!confirm('上一次 GPT 请求可能已经完成。请先核对任务步骤。确认从中断处继续并允许再次请求 GPT？'))return;
        patch.confirmed_unknown=true;
      }
      const result=await api('jobs/'+job.id,patch);
      if(live()){U.notice(result.receipt);await refresh();}
    }
    async function showSteps(id){
      const item=await api('jobs/'+id);
      if(!live())return;
      const d=U.dialog(item.title);
      txt(d.body,describeJob(item));
      txt(d.body,'当前轮耗时 '+Math.floor(item.work)+' 秒 · 工具 '+item.tools+' 次 · 重试 '+item.attempts+' 次');
      txt(d.body,'最近执行轮 GPT 请求 '+item.requests+' 次（含重试）');
      steps(d,item);
    }
    function jobView(parent,job,dialog=null,allowed=null){
      const row=U.row(job.title,describeJob(job));
      txt(row.main,'#'+job.id+' · 更新于 '+stamp(job.updated));
      if(job.kind==='patrol'){
        row.actions.append(link('查看与管理','patrol/'+job.id));
        parent.append(row.element);
        return;
      }
      if(!dialog)row.actions.append(U.button('查看步骤',()=>showSteps(job.id)));
      const buttons={awaiting:['approve','edit','cancel'],queued:['pause','edit','cancel'],running:['pause','edit','cancel'],
        paused:['resume','edit','cancel'],failed:['retry','edit','cancel']};
      for (const action of buttons[job.state]||[]){
        if(job.kind==='workflow'&&action==='edit')continue;
        if(allowed&&!allowed.includes(action))continue;
        row.actions.append(U.button(actions[action],async()=>{
          const fresh=action==='edit'?await api('jobs/'+job.id):job;
          if(live()){dialog?.element.close();await change(fresh,action);}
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
    function taskControls(info,enabled){
      const cfg=info.settings,task=info.continuation;
      const panel=U.card('私聊任务与连接');
      const states={waiting:'等待补充',processing:'正在核对资料',ambiguous:'请选择补充资料',submitted:'已关联任务'};
      if(states[task.state]){
        const detail=task.job?'任务 #'+task.job:'自动接续至 '+stamp(task.until)+'（北京时间）';
        const row=U.row(states[task.state]+' · '+task.expected,detail);
        const decide=async(action,id)=>{
          if(action==='dismiss'&&!confirm('放弃本次资料接续？已上传的文件会保留。'))return;
          await api('continuation',{token:task.token,action,id});
          if(live())await refresh();
        };
        if(task.state==='ambiguous'){
          for(const id of task.candidates){
            row.actions.append(U.button('使用文件 #'+id,()=>decide('choose',id),{disabled:!enabled}));
          }
        }else if(task.candidates.length&&!task.job){
          txt(row.main,'候选文件 · '+task.candidates.map(id=>'#'+id).join('、'));
        }
        if(task.job)row.actions.append(U.button('查看关联任务',()=>showSteps(task.job)));
        else{
          row.actions.append(U.link('核对文件','#global/documents'),U.button('放弃接续',()=>decide('dismiss')));
          if(task.state==='waiting')txt(row.main,'请在 QQ 私聊发送资料。收到唯一匹配的文件后会继续处理。');
        }
        panel.append(row.element);
      }
      const grid=node('div',undefined,'agent-switches');
      const configured=info.proxy_configured;
      const backupHint=!configured?'服务端尚未配置备用出口。':!cfg.connection?'需先开启 GPT 连接保护。':'只在直连建连失败时尝试可信备用出口。';
      for(const [key,title,hint] of [
        ['continuation','自动接续资料','主动索要资料后，在同一话题内等待匹配文件，最长 2 小时。'],
        ['recovery','断网后自动恢复','仅在确认请求未提交等可安全重试的情况下继续。'],
        ['connection','GPT 连接保护',info.dedicated?'私聊建连失败时短暂重试。专用线路中断时不会切换出口。':'私聊建连失败时短暂重试。关闭后同时停用备用出口。'],
        ['backup','备用出口',backupHint]
      ]){
        if(info.dedicated&&key==='backup')continue;
        const toggle=U.toggle(title,cfg[key],async value=>{
          if(key==='continuation'&&!value&&!confirm('关闭自动接续并清除等待补充的任务关联？已上传的文件会保留。'))return;
          await api('reliability',{key,value,revision:cfg.revision});
          if(live())await refresh();
        },hint);
        if(key==='backup'&&!cfg.backup&&(!configured||!cfg.connection))toggle.querySelector('button').disabled=true;
        grid.append(toggle);
      }
      panel.append(grid);
      return panel;
    }
    async function network(action){
      const generation=++seq;
      const detail=await api('network',action?{action}:undefined);
      if(!live()||seq!==generation)return;
      const dedicated=detail.mode==='dedicated',active=dedicated&&detail.verified;
      const card=U.card('GPT 网络健康');
      const status=U.row(dedicated?'GPT 专用线路':'沿用原有网络',
        detail.updated_at?'最近检查 · '+stamp(detail.updated_at)+'（北京时间）':'尚无线路检查记录');
      const stale=!detail.updated_at||Date.now()/1000-detail.updated_at>600;
      const summary=detail.paused?'已暂停':stale?'待复检':detail.healthy?'连接正常':'连接异常';
      status.actions.append(U.badge(detail.verified?'来源已核对':'来源待核对',detail.verified));
      if(dedicated)status.actions.append(U.badge(summary,summary==='连接正常',summary==='连接异常'));
      card.append(status.element);
      if(dedicated)txt(card,'私聊、群聊和后台 GPT 请求共用这条线路。暂停或断线时不会切换至其他出口。');
      if(!active)txt(card,'完成来源核对并在服务器启用专用线路后，可在此测试和管理连接。');
      if(detail.last_error)txt(card,'最近异常 · '+detail.last_error);

      const bar=group(),labels={test:'测试连接',restart:'重启专线',pause:'暂停请求',resume:'恢复请求'};
      const warnings={restart:'重启可能中断正在处理的 GPT 请求。确认重启专用线路？',
        pause:'将暂停私聊、群聊与后台任务的新 GPT 请求。确认暂停？'};
      if(active){
        for(const key of ['test','restart',detail.paused?'resume':'pause']){
          bar.append(U.button(labels[key],async()=>{
            if(warnings[key]&&!confirm(warnings[key]))return;
            const available=bar.querySelectorAll('button:enabled');
            for(const button of available)button.disabled=true;
            try{await network(key);}
            finally{for(const button of available)button.disabled=false;}
          },{disabled:key!=='pause'&&(!!detail.pending||detail.paused&&key!=='resume'),primary:key==='test',danger:key==='pause'}));
        }
      }
      bar.append(U.button('刷新状态',()=>network()),link('查看性能分析','perf'));
      card.append(bar);
      if(action&&!detail.pending)U.notice('已处理「'+labels[action]+'」，请查看当前线路状态。');
      if(detail.pending){
        txt(card,'正在处理 · '+(labels[detail.pending]||'线路操作')+'，页面会自动更新。');
        setTimeout(()=>{
          if(live()&&seq===generation)network().catch(e=>{if(live())U.notice(e.message,true);});
        },3000);
      }
      const metrics=U.card('近 24 小时 GPT 请求','按独立请求计算成功率，握手重试不重复计数。');
      const grid=node('div',undefined,'agent-grid');
      tile(grid,'请求成功率',detail.requests?(100*detail.successes/detail.requests).toFixed(1)+'%':'—');
      tile(grid,'成功 / 总请求',detail.successes+' / '+detail.requests);
      tile(grid,'连接复用',detail.reused+' 次');
      metrics.append(grid);
      const timing=node('div',undefined,'agent-grid');
      const duration=value=>value==null?'—':Math.round(value)+' ms';
      tile(timing,'TCP 建连',duration(detail.tcp_ms));
      tile(timing,'TLS 握手',duration(detail.tls_ms));
      tile(timing,'首包耗时',duration(detail.first_ms));
      metrics.append(timing);
      txt(metrics,'复用已有连接时无需重新建连和握手。没有计时样本的项目显示为 —。');
      content.replaceChildren(card,metrics);
      await window.KurisuStability?.mount(content,'network',live);
    }
    function autonomousPanel(info){
      const cfg=info.autonomous,usage=info.foreground;
      const panel=U.card('主人私聊 · GPT 自主模式');
      panel.append(U.toggle('启用 v5.3 自主模式',cfg.enabled,async enabled=>{
        await api('autonomous',{enabled,revision:cfg.revision});
        if(live())await refresh();
      },'仅在主人私聊中，允许 GPT 自主选择已授权的工具。每条消息最多请求 12 次，包含工具内请求、重试和最终回答。'));
      txt(panel,'近 '+days+' 天 · '+usage.turns+' 条消息，GPT 请求 '+usage.requests+' 次。仅记录工具名称、顺序、状态和耗时。');
      const states={ok:'成功',pending:'待确认',blocked:'已拦截',denied:'未授权',failed:'失败',error:'异常',timeout:'超时',cancelled:'已取消',invalid:'无效',skipped:'已跳过'};
      for(const turn of usage.recent){
        const details=node('details');
        details.append(node('summary',stamp(turn.at)+' · GPT '+turn.requests+' / 12 次 · 工具 '+turn.steps.length+' 步'));
        for(const step of turn.steps){
          const item=U.row(step.seq+'. '+step.name,(states[step.status]||'其他')+' · '+step.ms+' ms');
          item.main.style.overflowWrap='anywhere';
          details.append(item.element);
        }
        if(!turn.steps.length)txt(details,'本条消息没有工具记录。');
        panel.append(details);
      }
      return panel;
    }
    function metrics(info){
      const top=U.card(page==='usage'?'后台 GPT 用量':'性能分析','样本以北京时间汇总。仅统计机器人实际观测到的请求与计时。');
      const range=group();
      for(const n of [1,7,30])range.append(U.button(n+' 天',async()=>{days=n;await refresh();},{primary:n===days}));
      top.append(range);
      if(page==='perf')timingChart(top,info.samples);
      if(info.execution){
        const x=info.execution,b=info.batches;
        const grid=node('div',undefined,'agent-grid');
        for(const [title,n] of [['已记录规划步骤',x.plans],['工具步骤',x.workflow_tools],['独立复核',x.checks],['重新规划',x.replans]])tile(grid,title,n);
        top.append(grid);
        txt(top,'多步任务与 PDF 投递 · '+(Object.entries(x.deliveries).map(([k,n])=>(delivery[k]||k)+' '+n).join('，')||'暂无记录'));
        txt(top,'任务反馈 · '+(Object.entries(x.feedback).map(([k,n])=>(outcomes[k]||k)+' '+n).join('，')||'尚无评价'));
        txt(top,'仍有效的 PDF · GPT 请求 '+x.active_pdf_requests+' 次，调整 '+x.active_pdf_corrections+' 次');
        if(b)txt(top,'Qwen 重复工作 · 成功 '+b.completed+' / '+b.attempts+' 批，共 '+b.items+' 条，合批减少 '+b.combined+' 次辅助请求。');
      }
      if(page==='usage'){
        content.append(autonomousPanel(info));
        txt(top,'今日后台请求 '+info.requests+' 次 · 服务商未上报的 Token 用量显示为 —');
        const f=node('div',undefined,'workspace-form');
        const chosen=U.select(f,'复杂研究协作','team',[['on','自动并行'],['off','单模型']],info.team?.enabled?'on':'off');
        const maximum=U.field(f,'复杂研究每轮 GPT 请求上限（1–12）','team_limit',info.team?.limit||12,'number');
        maximum.min='1';maximum.max='12';
        f.append(U.button('保存研究设置',async()=>{await api('team',{enabled:chosen.value==='on',limit:Number(maximum.value)});U.notice('研究设置已保存。');await refresh();}));
        const warn=U.field(f,'每日提醒阈值','warn',info.limits.warn,'number');
        const cap=U.field(f,'后台请求硬上限（0 表示关闭）','limit',info.limits.limit,'number');
        const perRun=U.field(f,'每轮任务 GPT 请求上限（1–12）','per_run',info.limits.per_run||12,'number');
        perRun.min='1';perRun.max='12';
        top.append(f,U.button('保存额度设置',async()=>{
          await api('config',{warn:Number(warn.value),limit:Number(cap.value),per_run:Number(perRun.value)});U.notice('额度设置已保存。');await refresh();
        }));
      }else{
        const rt=info.runtime;
        connectionHealth(top,info.gpt_health);
        txt(top,'运行模式 '+(rt.engine||'Python')+' · CPU '+(rt.cpu??'—')+'% · 常驻内存 '+(rt.rss??'—')+' MiB');
        top.append(U.link('群聊记忆与分流数据','#global/runtime'),node('h3','各环节计时'));
      }
      const rows=info.samples.filter(x=>page==='perf'||['gpt','gpt_attempt','qwen','deepseek'].includes(x.stage));
      if(!rows.length)U.empty(top,'暂时没有可用样本。');
      for(const x of rows){
        const item=U.row((sourceLabels[x.source]||x.source)+' · '+(stages[x.stage]||x.stage),x.count+' 次，失败 '+x.failures+' 次');
        if(page==='perf')txt(item.main,'耗时 P50 / P95 / P99 · '+[x.p50,x.p95,x.p99].map(v=>v??'—').join(' / ')+' ms');
        else if(x.stage!=='gpt_attempt')txt(item.main,'输入 / 输出 Token · '+(x.input??'—')+' / '+(x.output??'—')+'，首包 P95 '+(x.first??'—')+' ms');
        top.append(item.element);
      }
      content.append(top);
    }
    let taskScope='0',taskCategory='',taskStage='';
    async function inventory(generation){
      const directory=U.state.directory||await U.api('groups');
      if(!live()||generation!==seq)return;
      const card=U.card('统一任务列表','按最近更新时间排列，时间均为北京时间。群范围仅显示本群下载任务。');
      const filters=node('div',undefined,'workspace-form');
      const scopes=[['0','主人私聊'],...directory.items.filter(g=>g.allowed).map(g=>[g.id,g.name+' · '+g.id])];
      const scope=U.select(filters,'任务范围','scope',scopes,taskScope);
      const choices=[['','全部类型'],['research','研究与委托'],['monitor','定时与监控'],['patrol','巡查'],
        ['goal','长期目标'],['ddl','DDL 提醒'],['download','下载']];
      const category=U.select(filters,'任务类型','category',choices,taskCategory);
      const stage=U.select(filters,'任务状态','stage',[['','全部状态'],['active','进行中'],['awaiting','待确认'],
        ['paused','已暂停'],['failed','失败'],['ended','已结束']],taskStage);
      const available={...actions,edit:'修改',cancel:'取消',complete:'完成',delete:'删除',check:'立即检查',resend:'重发',resend_file:'以文件重发'};
      const list=node('div'),bar=group();
      list.setAttribute('aria-live','polite');
      filters.append(U.button('刷新任务',()=>load()));
      card.append(filters,list,bar);
      content.replaceChildren(card);
      let request=0;
      async function load(){
        const mine=++request;
        taskScope=scope.value;taskStage=stage.value;
        category.disabled=taskScope!=='0';
        if(category.disabled)category.value='download';
        taskCategory=category.value;
        list.replaceChildren(node('p','读取中…','muted'));bar.replaceChildren();
        const params=new URLSearchParams({group:taskScope,category:taskCategory,stage:taskStage,offset});
        let result;
        try{result=await api('tasks?'+params);}
        catch(e){
          if(!live()||generation!==seq||mine!==request)return;
          list.replaceChildren(node('p',e.message,'muted'));
          return;
        }
        if(!live()||generation!==seq||mine!==request)return;
        list.replaceChildren();
        const names={...labels,workflow:'多步委托',goal:'长期目标',patrol:'巡查',ddl:'DDL 提醒',pixiv:'Pixiv 下载',bili:'B站下载'};
        for(const task of result.items){
          const row=U.row(task.title,names[task.kind]+' · #'+task.id+' · '+task.frequency);
          row.main.style.overflowWrap='anywhere';
          row.main.append(U.badge(task.label,['queued','running','done','sent','completed'].includes(task.state),!!task.reason||!!task.todo));
          txt(row.main,'下一次 · '+(task.next_at?stamp(task.next_at):'暂无安排')+(task.ends?'　截止 · '+stamp(task.ends):''));
          txt(row.main,'最近结果 · '+(task.result||'暂无记录'));
          if(task.reason)txt(row.main,'异常原因 · '+task.reason);
          if(task.todo)txt(row.main,'待办 · '+task.todo);
          txt(row.main,'可用操作 · '+(task.actions.map(key=>available[key]).join('、')||'仅查看'));
          const id=encodeURIComponent(task.id);
          if(task.kind==='goal'){
            row.actions.append(link('目标详情','goals/'+id),link('核对事件','events/'+id));
          }else if(task.kind==='patrol')row.actions.append(link('查看巡查','patrol/'+id));
          else if(task.kind==='ddl')row.actions.append(U.link('管理提醒','#global/reminders'));
          else if(task.category==='download'){
            row.actions.append(U.link('管理下载',result.group==='0'?'#global/tasks':'#group/'+result.group+'/tasks'));
          }else row.actions.append(U.button('查看与管理',async()=>{
            const fresh=await api('jobs/'+id);
            if(!live()||generation!==seq||mine!==request)return;
            if(fresh.version!==task.version||fresh.state!==task.state){
              U.notice('任务已变化，请核对最新状态。');await load();return;
            }
            const d=U.dialog(fresh.title);
            jobView(d.body,fresh,d,task.actions);
            steps(d,fresh);
          }));
          list.append(row.element);
        }
        if(!result.items.length)U.empty(list,'当前范围没有符合条件的任务。');
        if(offset||result.more){
          const move=delta=>{offset+=delta;return load();};
          bar.append(U.button('上一页',()=>move(-20),{disabled:!offset}),
            node('span','第 '+(offset/20+1)+' 页'),
            U.button('下一页',()=>move(20),{disabled:!result.more}));
        }
      }
      scope.onchange=category.onchange=stage.onchange=event=>{
        if(event.target===scope)category.value='';
        offset=0;load().catch(e=>{if(live()&&generation===seq)U.notice(e.message,true);});
      };
      await load();
    }
    async function refresh(){
      if(page==='goals'||page==='events')return window.KurisuGoals.render(content,route,live);
      if(page==='sites')return window.KurisuSites.render(content,live);
      if(['query','patrol','calendar','history','notifications'].includes(page)){
        await window.KurisuPatrol.render(content,route,live);
        if(page==='notifications'&&live())await window.KurisuStability?.mount(content,page,live);
        return;
      }
      if(page==='network')return network();
      const generation=++seq;
      if(page==='inventory')return inventory(generation);
      if(page==='tools')return window.KurisuOwnerTools.render(content,live);
      if(page==='usage'||page==='perf'){
        const stats=await api('metrics?days='+days);
        if(!live()||seq!==generation)return;
        content.replaceChildren();metrics(stats);return;
      }
      const [result,reliability]=await Promise.all([
        api('overview?view='+(recovering?'recovery':page)+'&offset='+offset),
        page==='jobs'?api('reliability'):null
      ]);
      if(!live()||seq!==generation)return;
      content.replaceChildren();
      const intro=U.card(links[page],page==='home'?'私人任务、报告及待确认事项，仅主人可见。':'');
      const toolbar=group();
      toolbar.append(U.button('新建任务',()=>makeJob(result),{primary:true,disabled:!result.enabled}),U.button('刷新',refresh));
      if(['home','jobs','monitor'].includes(page))toolbar.append(link('新建巡查与定时任务','patrol'));
      if(page==='monitor')txt(intro,'这里管理单来源研究和监控。多来源巡查、重复提醒和定点任务在「巡查中心」管理。');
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
      if(reliability){
        toolbar.append(U.button(recovering?'查看全部任务':'待恢复 · '+reliability.recovering,async()=>{
          recovering=!recovering;offset=0;await refresh();
        },{primary:recovering}),link('GPT 连接健康','perf'));
        content.append(taskControls(reliability,result.enabled));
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
      const hasGoals=page==='pending'&&await window.KurisuGoals.pending(content,()=>live()&&seq===generation);
      if(!live()||seq!==generation)return;
      if(page==='jobs')pdfHistory(content,result.exports);
      if(page==='reports')reports(intro,result.reports);
      else{
        if(!result.items.length&&!hasGoals)U.empty(intro,recovering?'没有等待恢复的任务。':page==='pending'?'暂无待确认的个人任务。':'还没有任务。');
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
    if(live() && page==='jobs' && /^[a-zA-Z0-9_-]{1,80}$/.test(route.item||''))await showSteps(route.item);
  }
  return {render,links};
})();
