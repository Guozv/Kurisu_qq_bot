"use strict";
window.KurisuProjectHub = (() => {
  const U = window.KurisuUI, node = U.node;
  const api = (endpoint,body) => U.api('agent/'+endpoint,body);
  const controls = () => node('div',undefined,'control-actions');
  const projectName = (list,id) => id ? list.find(p=>p.id===id)?.name||'原项目不可用' : '通用信息';
  const fileState = {ready:'可检索',running:'解析中',queued:'等待解析',failed:'解析失败'};
  const memoryType = {semantic:'事实',procedure:'习惯',episode:'经历',working:'工作记忆'};

  async function submit(token,path,body){
    if(!U.live(token))return;
    await api(path,body);
    if(U.live(token)){
      U.notice('已更新。');
      await U.reload();
    }
  }

  function pager(parent,view,total,load){
    const step=view.page_size,offset=view.offset;
    if(!offset&&total<=step)return;
    const nav=controls();
    nav.append(U.button('上一页',()=>load(offset-step),{disabled:!offset}),
      node('span','第 '+(1+Math.floor(offset/step))+' 页','muted'),
      U.button('下一页',()=>load(offset+step),{disabled:offset+step>=total}));
    parent.append(nav);
  }

  function jobRow(job,token,project){
    const info=[project,job.label,job.schedule,job.state==='queued'?'下次执行 '+U.stamp(job.next_at):''];
    const row=U.row(job.title,info.filter(Boolean).join(' · '));
    const change=action=>submit(token,'jobs/'+job.id,{action,version:job.version});
    if(job.state==='awaiting'){
      if(job.expired)row.actions.append(U.link('审批已过期，重新编辑','#global/agent/pending'));
      else row.actions.append(U.button('批准规则',()=>confirm('确认按此规则启动任务？\n'+job.title+'\n'+job.schedule)&&change('approve'),{primary:true}));
      row.actions.append(U.button('拒绝任务',()=>confirm('取消待确认任务「'+job.title+'」？')&&change('cancel')));
    }else if(['queued','running'].includes(job.state)){
      row.actions.append(U.button('暂停执行',()=>change('pause')));
    }else if(job.state==='paused'){
      row.actions.append(U.button('恢复执行',()=>change('resume')));
    }
    return row;
  }

  async function pending(parent,token,full=false){
    const host=U.card('需要我处理');
    const labels={approvals:'任务审批',drafts:'邮件提醒草稿',records:'待核对记忆',proposals:'项目草稿'};
    async function load(offset=0){
      const view=await api('projects/attention?offset='+offset);
      if(!U.live(token))return;
      host.replaceChildren(node('h2','需要我处理 · '+view.total));
      const nav=controls();
      nav.append(U.link(full?'查看项目工作区':'查看全部事项',full?'#global/projects':'#global/projects/attention'));
      host.append(nav);
      if(!view.total)U.empty(host,'暂无待处理事项。');
      const choices=[['0','通用信息'],...view.choices.map(p=>[String(p.id),p.name])];
      for(const [key,label] of Object.entries(labels)){
        const page=view[key];
        if(!page.items.length)continue;
        host.append(node('h3',label+' · '+page.total));
        for(const item of page.items.slice(0,full?view.page_size:1)){
          let row;
          if(key==='approvals'){
            row=jobRow(item,token,projectName(view.choices,item.project_id));
          }else if(key==='drafts'){
            const target=item.reminder?'更新提醒 #'+item.reminder:'新建提醒';
            const act=action=>submit(token,'mail/drafts/'+item.id,{action});
            const deadline=(item.old_due?U.stamp(item.old_due)+' → ':'')+U.stamp(item.due);
            row=U.row(item.title,[item.project,'截止 '+deadline,item.subject||'无主题'].filter(Boolean).join(' · '));
            row.actions.append(U.link('邮件中心','#global/mail'),
              U.button(target,()=>confirm(target+'「'+item.title+'」？\n截止 '+deadline)&&act('approve'),{primary:true}),
              U.button('忽略草稿',()=>act('reject')));
            if(item.old_due&&item.reminder)row.actions.append(U.button('另建提醒',()=>
              confirm('保留原提醒，另建「'+item.title+'」？\n截止 '+U.stamp(item.due))&&act('create')));
          }else if(key==='proposals'){
            row=U.row(item.name,item.keywords.join('、')||'暂无匹配关键词');
            const act=action=>submit(token,'memory/projects',{action,project:item.id,version:item.version,confirmed:true});
            row.actions.append(U.button('采纳项目',()=>confirm('建立项目「'+item.name+'」？')&&act('confirm'),{primary:true}),
              U.button('丢弃草稿',()=>confirm('删除项目草稿「'+item.name+'」？')&&act('delete')));
          }else{
            row=U.row(item.text,projectName(view.choices,item.project)+' · '+(item.previous?'与已保存内容冲突':item.status==='pending'?'待确认归属':'待核实'));
            if(item.previous)row.main.append(node('p','当前记录 · '+item.previous));
            const act=(action,project)=>submit(token,'memory/records',{action,item:item.id,version:item.version,project});
            const pick=node('div',undefined,'workspace-toolbar');
            const sel=U.select(pick,'归入项目','project-'+item.id,choices,String(item.project));
            row.main.append(pick);
            row.actions.append(U.button('采用记忆',()=>{
              const id=Number(sel.value);
              if(confirm('确认将这条记忆归入「'+projectName(view.choices,id)+'」？如有冲突，旧记录将失效。\n'+item.text))return act('confirm',id);
            },{primary:true}),U.button('移除候选',()=>confirm('删除这条候选记忆及历史版本？')&&act('forget')));
          }
          host.append(row.element);
        }
      }
      if(full)pager(host,view,Math.max(...Object.keys(labels).map(key=>view[key].total)),load);
      if(!host.parentElement)parent.append(host);
      return view.total;
    }
    return load();
  }

  async function report(item,token){
    const result=await api('reports/'+item.id);
    if(!U.live(token))return;
    const d=U.dialog(result.title);
    d.body.append(node('strong',result.summary),node('p',result.body,'agent-body'));
    for(const source of result.sources){
      if(!/^https?:\/\//.test(source.url))continue;
      const link=U.link(source.title||source.url,source.url);
      link.target='_blank';link.rel='noreferrer noopener';
      d.body.append(link,node('p',source.checked,'muted'));
    }
  }

  async function history(item,token){
    const view=await api('memory/'+item.id+'/history');
    if(!U.live(token))return;
    const d=U.dialog('记忆 #'+item.id+' 的历史版本');
    if(!view.items.length)U.empty(d.body,'尚未更正过这条记忆。');
    for(const old of view.items)d.body.append(node('p','v'+old.version+' · '+U.stamp(old.at)+'\n'+old.text,'workspace-preview'));
  }

  async function render(root,route,token){
    if(route.kind!=='global')return;
    if(route.page==='attention')return pending(root,token,true);
    const project=/^\d+$/.test(route.page||'')?'&project='+route.page:'';
    const types={jobs:'任务',reports:'研究报告',files:'文件',entities:'人物与设备',memories:'其他记忆'};
    let selected=Object.hasOwn(types,route.item)?route.item:'',seq=0;
    async function load(offset=0){
      const current=++seq;
      const view=await api('projects?offset='+offset+project);
      if(!U.live(token)||current!==seq)return;
      const pid=view.selected,projects=view.projects;
      const archived=projects.find(p=>p.id===pid)?.status==='archived';
      const header=U.card('私聊当前项目 · '+projectName(projects,view.current),'浏览项目不会改变私聊范围。选择下方按钮可切换私聊项目。');
      const toolbar=node('div',undefined,'workspace-toolbar');
      const list=[['0','通用信息'],...projects.map(p=>[String(p.id),p.name+(p.status==='archived'?'（已归档）':'')])];
      const selector=U.select(toolbar,'正在浏览','browse-project',list,String(pid));
      selector.onchange=()=>{location.hash='#global/projects/'+selector.value+'/'+selected;};
      if(!archived&&pid!==view.current)toolbar.append(U.button('切换私聊项目',()=>submit(token,'memory/projects',{action:'switch',project:pid}),{primary:true}));
      toolbar.append(U.link('管理项目','#global/private-memory'),U.link('需要我处理','#global/projects/attention'));
      header.append(toolbar);
      if(!selected)selected=Object.keys(types).find(key=>view[key].total)||'jobs';
      const tabs=node('nav',undefined,'agent-links');
      tabs.setAttribute('aria-label','项目内容');
      for(const [key,name] of Object.entries(types)){
        const link=U.link(name+' · '+view[key].total,'#global/projects/'+pid+'/'+key);
        if(key===selected)link.setAttribute('aria-current','page');
        tabs.append(link);
      }
      header.append(tabs);
      const path='#global/documents/'+pid;
      const related={jobs:['任务中心','#global/agent/jobs'],reports:['全部报告','#global/agent/reports'],
        files:['管理项目文件',path],entities:['管理人物与设备',path],memories:['管理私人记忆','#global/private-memory']};
      const listCard=U.card(projectName(projects,pid)+' · '+types[selected]);
      listCard.append(U.link(...related[selected]));
      const page=view[selected];
      for(const item of page.items){
        let row;
        if(selected==='jobs'){
          row=jobRow(item,token);
        }else if(selected==='reports'){
          row=U.row(item.title,U.stamp(item.created));
          row.actions.append(U.button('阅读报告',()=>report(item,token)));
        }else if(selected==='files'){
          row=U.row('#'+item.id+' '+item.name,[fileState[item.status],(item.size/1024).toFixed(1)+' KiB',
            item.expires?'到期 '+U.stamp(item.expires):'长期保存'].join(' · '));
          if(!archived&&view.documents_enabled)row.actions.append(U.link('下载文件','/api/workspace/agent/documents/'+item.id+'/download?version='+item.version));
        }else{
          const entity=selected==='entities';
          row=U.row(entity?item.subject+' · '+item.attribute+' → '+item.value:item.text,
            entity?[item.category,'可信度 '+Math.round(100*item.confidence)+'%',U.stamp(item.since)].join(' · '):
              [memoryType[item.kind],U.stamp(item.updated)].join(' · '));
          row.actions.append(U.button('查看历史',()=>history(item,token)));
        }
        listCard.append(row.element);
      }
      if(!page.items.length)U.empty(listCard,'本项目暂无'+types[selected]+'。');
      pager(listCard,view,page.total,load);
      root.replaceChildren(header,listCard);
    }
    await load();
  }
  return {render,pending};
})();
