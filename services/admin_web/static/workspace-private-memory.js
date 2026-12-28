"use strict";
window.KurisuPrivateMemory = (() => {
  const U = window.KurisuUI;
  const path = 'agent/memory';
  const origins = {owner:'主人确认',auto:'自动学习',report:'任务报告'};
  const statuses = {active:'生效中',candidate:'待补充证据',pending:'待确认归属',invalid:'已失效'};
  const projectLabels = {active:'可用',archived:'已归档',pending:'待确认'};
  const group = () => U.node('div',undefined,'control-actions');
  function form(parent) {
    const box = U.node('div',undefined,'workspace-toolbar');
    parent.append(box);
    return box;
  }
  function close(d) {
    if(d.element.isConnected)d.element.close();
  }
  function submitDialog(d,label,action) {
    d.footer.append(U.button('取消',()=>close(d)),U.button(label,async()=>{
      try { await action(); close(d); }
      catch(e){ d.error.textContent=e.message; }
    },{primary:true}));
  }
  async function render(root,data,route,token) {
    if(route.kind==='group'||route.group)return;
    const box=U.node('section',undefined,'memory-view');
    root.append(box);
    const filter={project:null,status:'',offset:0,query:''};
    let seq=0;
    async function save(endpoint,body) {
      await U.api(path+endpoint,body);
      if(!U.live(token))return;
      U.notice('已更新私人设置和记忆。');
      await load();
    }
    function drawProjects(view,choices,active) {
      const title=view.projects.find(p=>p.id===view.settings.active)?.name;
      const card=U.card('项目管理', '当前范围 · '+(title||'通用信息')+
        '。可用项目会根据名称、关键词或引用的报告匹配，归属不清时先等待确认。');
      const edit=p=>{
        const d=U.dialog(p?'编辑项目':'新建项目');
        const fields=form(d.body);
        const name=U.field(fields,'项目名称','name',p?.name||'');
        name.maxLength=64;
        const keywords=U.field(fields,'匹配关键词（逗号分隔）','keywords',p?.keywords.join('，')||'');
        keywords.placeholder='例如 Kurisu，聊天机器人';
        submitDialog(d,p?'保存修改':'确认创建',()=>save('/projects',{
          action:p?'edit':'create',project:p?.id||0,version:p?.version||null,
          name:name.value.trim(),keywords:keywords.value.split(/[,，、\n]/).map(s=>s.trim()).filter(Boolean),confirmed:true
        }));
      };
      const buttons=group();
      buttons.append(U.button('新建项目',()=>edit(null),{primary:true}),
        U.button('切回通用',()=>save('/projects',{action:'switch',project:0}),{disabled:!title}));
      card.append(buttons);
      if(!view.projects.length)U.empty(card,'还没有项目。私聊中提出的新项目会先出现在这里，确认后生效。');
      for(const p of view.projects) {
        const area=U.row(p.name,(p.keywords.join(' · ')||'仅匹配项目名称')+' · '+U.stamp(p.updated));
        area.main.append(U.badge(projectLabels[p.status],p.status==='active',p.status==='pending'));
        if(p.status!=='pending')area.actions.append(U.link('打开工作区','#global/projects/'+p.id));
        const change=(action,extra={})=>save('/projects',{project:p.id,version:p.version,action,...extra});
        if(p.status==='pending')area.actions.append(U.button('确认创建',()=>change('confirm'),{primary:true}));
        if(p.status==='active')area.actions.append(
          U.button('切换到此项目',()=>change('switch'),{disabled:p.id===view.settings.active&&view.settings.pinned}),
          U.button('归档',async()=>{
            if(!confirm('归档后将暂停召回本项目记忆。'))return;
            if(filter.project===p.id)filter.project=null;
            await change('archive');
          }));
        if(p.status==='archived')area.actions.append(U.button('恢复',()=>change('restore')));
        area.actions.append(U.button('编辑',()=>edit(p)));
        const targets=active.filter(i=>i.id!==p.id).map(i=>[String(i.id),i.name]);
        if(p.status!=='pending'&&targets.length)area.actions.append(U.button('合并',()=>{
          const d=U.dialog('合并项目');
          const sel=U.select(form(d.body),'目标项目','merge',targets);
          d.body.append(U.node('p','将「'+p.name+'」的记忆和文件移动到所选项目，随后删除原项目。','muted'));
          submitDialog(d,'确认合并',async()=>{
            filter.project=null;
            await change('merge',{target:Number(sel.value),confirmed:true});
          });
        }));
        area.actions.append(U.button(p.status==='pending'?'驳回':'删除',async()=>{
          if(!confirm('删除项目「'+p.name+'」及其私人记忆、文件、历史和索引？该操作无法撤销。'))return;
          if(filter.project===p.id)filter.project=null;
          await change('delete',{confirmed:true});
        },{danger:true}));
        card.append(area.element);
      }
      return card;
    }

    function drawRecords(view,choices) {
      const card=U.card('私人记忆','仅用于主人私聊。自动偏好需要两份不同证据。聊天中的「记住……」会直接保存。');
      const active=view.settings.memory;
      const controls=group();
      card.append(controls);
      const edit=(item,mode)=>{
        const d=U.dialog(mode==='create'?'新增记忆':mode==='confirm'?'确认记忆':mode==='edit'?'更正记忆':'调整归属');
        const fields=form(d.body);
        const sel=U.select(fields,'记忆归属','project-id',choices,String(item?.project??filter.project??0));
        const kind=mode==='create'?U.select(fields,'记忆类型','kind',Object.entries(view.kinds),'semantic'):null;
        const body=mode==='create'||mode==='edit'?U.field(fields,'记忆内容','text',item?.text||'','textarea'):null;
        if(body) { body.maxLength=600;body.rows=5; }
        else d.body.append(U.node('p',item.text,'workspace-preview'));
        d.body.append(U.node('p','工作记忆保存 24 小时，其他主人确认的信息长期保留。请勿填写凭据或验证码。','muted'));
        submitDialog(d,'确认保存',()=>save('/records',{action:mode,item:item?.id||0,
          version:item?.version||null,project:Number(sel.value),kind:kind?.value||item?.kind,text:body?.value.trim()||''}));
      };
      controls.append(U.button('新增记忆',()=>edit(null,'create'),{primary:true,disabled:!active}),
        U.button('清空私人记忆',async()=>{
          if(!confirm('永久清空全部私人记忆、历史版本、待学习内容及索引？项目、任务、报告、邮件及 DDL 将保留。'))return;
          filter.offset=0;
          await save('/records',{action:'clear',confirmed:true,version:view.settings.epoch});
        },{danger:true}));
      const fields=form(card);
      const all=[['','全部项目'],['0','通用信息'],...view.projects.filter(p=>p.status!=='pending').map(p=>[String(p.id),p.name])];
      const sel=U.select(fields,'项目范围','filter',all,String(filter.project??''));
      const status=U.select(fields,'记忆状态','status',[['','所有状态'],...Object.entries(statuses)],filter.status);
      const query=U.field(fields,'搜索私人记忆','query',filter.query,'search');
      query.maxLength=80;
      fields.append(U.button('查询',async()=>{
        filter.query=query.value.trim();
        filter.project=sel.value===''?null:Number(sel.value);
        filter.status=status.value;
        filter.offset=0;
        await load();
      }));
      if(!view.items.length)U.empty(card,'没有符合条件的私人记忆。');
      for(const item of view.items) {
        const proj=view.projects.find(p=>p.id===item.project);
        const detail = [view.kinds[item.kind],proj?.name||(item.status==='pending'?'项目待确认':'通用'),
          origins[item.origin],item.evidence?'独立证据 '+item.evidence+' 份':'',
          item.indexed?'向量就绪':'', '已召回 '+item.hits+' 次', '更新于 '+U.stamp(item.updated),
          item.expires?'截止 '+U.stamp(item.expires):''].filter(Boolean).join(' · ');
        const area=U.row('#'+item.id+' '+item.text,detail);
        area.main.append(U.badge(proj?.status==='archived'?'已归档':statuses[item.status],
          active&&item.status==='active'&&proj?.status!=='archived',item.status!=='active'));
        if(item.status!=='active'&&item.status!=='invalid')area.actions.append(U.button('确认',()=>edit(item,'confirm'),{primary:true}));
        if(proj?.status!=='archived')area.actions.append(U.button('更正',()=>edit(item,'edit')));
        if(item.status!=='pending')area.actions.append(U.button('调整归属',()=>edit(item,'move')));
        area.actions.append(U.button('历史',async()=>{
          const result=await U.api(path+'/'+item.id+'/history');
          if(!U.live(token))return;
          const d=U.dialog('历史版本');
          if(!result.items.length)U.empty(d.body,'尚未更正过这条记忆。');
          for(const old of result.items)d.body.append(U.node('p','v'+old.version+' · '+U.stamp(old.at)+'\n'+old.text,'workspace-preview'));
        }));
        area.actions.append(U.button('忘记',async()=>{
          if(confirm('删除这条记忆及其历史版本和向量？'))await save('/records',{action:'forget',item:item.id,version:item.version});
        },{danger:true}));
        card.append(area.element);
      }
      const pager=group();
      pager.append(U.button('上一页',()=>{filter.offset-=25;return load();},{disabled:!view.offset}),
        U.node('span','共 '+view.total+' 条','muted'),
        U.button('下一页',()=>{filter.offset+=25;return load();},{disabled:view.offset+25>=view.total}));
      card.append(pager);
      return card;
    }

    async function load() {
      const request=++seq;
      const view=await U.api(path+'/search',filter);
      if(!U.live(token)||seq!==request)return;
      const cfg=view.settings;
      const active=view.projects.filter(p=>p.status==='active');
      const choices=[['0','通用信息'],...active.map(p=>[String(p.id),p.name])];
      const top=group();
      const settings=U.card('私人设置','仅在主人私聊中使用。待学习 '+view.learning_queue+' 条。');
      const toggle=key=>async value=>{
        if(key==='private_qwen'&&value&&!confirm('允许将已选任务所需的脱敏邮件正文、私聊和记忆等发送到第三方 Qwen 服务器？'))return;
        await save('/policy',{changes:{[key]:value},revision:cfg.revision});
      };
      settings.append(U.toggle('启用私人记忆',cfg.memory,toggle('memory')),
        U.toggle('从主人发言中学习',cfg.learning,toggle('learning'),'关闭会丢弃待学习内容。后台通知和助手回复不会当作主人的偏好证据。'));
      const aux=U.card('私人 Qwen 分流','仅批量摘录脱敏原文，与群聊开关独立。任务规划、反证检查和最终结论由 GPT 负责。聊天无需等待摘录完成。');
      const stats=view.batch;
      if(stats){
        const rate=stats.attempts?(100*stats.completed/stats.attempts).toFixed(1)+'%':'暂无数据';
        aux.append(U.node('p','近 7 天 · 已请求 '+stats.attempts+' 批，完成 '+stats.completed+' 批（'+rate+'），共 '+stats.items+' 条。按每条单独请求估算，合并少发 '+stats.combined+' 次。','muted'),
          U.node('p','主动取消或撤权 '+stats.cancelled+' 批，繁忙等跳过 '+stats.skipped+' 批。取消计入已请求，跳过不计入。','muted'));
      }
      aux.append(U.toggle('私人任务使用 Qwen',cfg.private_qwen,toggle('private_qwen')));
      for(const [key,label] of Object.entries(view.tasks))aux.append(U.toggle(label,cfg['qwen_'+key],toggle('qwen_'+key)));
      const cards=[settings,drawProjects(view,choices,active),drawRecords(view,choices),aux];
      for(const [index,title] of ['私人设置','项目管理','私人记忆','私人分流'].entries()) {
        top.append(U.button(title,()=>cards[index].scrollIntoView({block:'start'})));
      }
      box.replaceChildren(top,...cards);
    }
    await load();
  }
  return {render};
})();
