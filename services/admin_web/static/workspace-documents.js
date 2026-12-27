"use strict";
window.KurisuDocuments = (() => {
  const U=window.KurisuUI, node=U.node;
  const base='agent/documents';
  const controls=()=>node('div',undefined,'control-actions');
  const local=(text)=>node('p',text,'muted');
  const statuses={ready:'可检索',queued:'等待解析',running:'解析中',failed:'解析失败'};
  const origins={owner:'已确认',auto:'自动学习',report:'来自报告'};
  async function render(root,route,token){
    if(route.kind!=='global')return;
    let pid=/^\d+$/.test(route.page||'')?Number(route.page):0, offset=0, seq=0;
    const live=()=>U.live(token);
    async function preview(file){
      const d=U.dialog(file.name);
      const body=d.body;
      let start=0;
      async function page(){
        const view=await U.api(base+'/'+file.id+'/preview?version='+file.version+'&offset='+start);
        if(!live()||!d.element.isConnected)return;
        body.replaceChildren();
        for(const part of view.items)body.append(node('h3',part.location),node('pre',part.body,'preview-text'));
        if(!view.items.length)U.empty(body,view.file.info||statuses[view.file.status]);
        const nav=controls();
        nav.append(U.button('前 10 段',async()=>{start-=10;await page();},{disabled:!start}),
          U.button('后 10 段',async()=>{start+=10;await page();},{disabled:!view.more}));
        body.append(nav);d.element.scrollTop=0;
      }
      await page();
    }
    async function load(){
      const current=++seq;
      const view=await U.api(base+'?project='+pid+'&offset='+offset);
      if(!live()||current!==seq)return;
      const active=view.projects.filter(p=>p.status==='active');
      const all=[['0','通用资料'],...view.projects.map(p=>[String(p.id),p.name+(p.status==='archived'?'（已归档）':'')])];
      const choices=[['0','通用资料'],...active.map(p=>[String(p.id),p.name])];
      const enabled=view.enabled&&(pid===0||active.some(x=>x.id===pid));
      const title=view.projects.find(p=>p.id===pid)?.name||'通用资料';
      const intro=U.card('项目资料','QQ 私聊发送文件默认保留 24 小时。');
      const header=node('div',undefined,'workspace-toolbar');
      const selector=U.select(header,'工作区项目','doc-project',all,String(pid));
      selector.onchange=()=>{location.hash='#global/documents/'+selector.value;};
      header.append(U.link('打开工作区','#global/projects/'+pid),U.link('管理项目','#global/private-memory'),U.button('刷新',load));
      intro.append(header,U.toggle('私人文件处理',view.enabled,async value=>{
        await U.api('agent/memory/policy',{changes:{documents:value},revision:view.revision});
        await load();
      },'关闭后停止导入、检索和处理，已有临时文件仍按时清理。'));
      const uploads=U.card('上传至「'+title+'」','每份上限 20 MiB。支持 PDF、DOCX、PPTX、XLSX、CSV、文本、源代码及常见图片。');
      const fields=node('div',undefined,'workspace-form');
      const input=U.field(fields,'选择文件','file','','file');
      input.disabled=!enabled;
      const retention=U.select(fields,'保留方式','retention',[['temporary','临时使用 24 小时'],['save','长期保存']], 'temporary');
      uploads.append(fields,U.button('上传文件',async()=>{
        const f=input.files[0];
        if(!f||!f.size||f.size>20*1024*1024)throw Error('请选择 20 MiB 以内的非空文件。');
        if(retention.value==='save'&&!confirm('确认长期保存此文件到「'+title+'」？'))return;
        const headers={'Content-Type':'application/octet-stream','X-Project':String(pid),
          'X-Retention':retention.value,'X-Filename-B64':btoa(String.fromCharCode(...new TextEncoder().encode(f.name)))};
        const r=await request('/api/workspace/'+base+'/upload',{method:'POST',headers,body:f,timeoutMs:90000});
        const file=await r.json();
        if(live()){U.notice('已接收文件 #'+file.id+'，机器人会自动解析。');offset=0;await load();}
      },{primary:true,disabled:!enabled}));
      const list=U.card('资料库 · '+view.total,'私聊引用文件编号即可提问，例如「文件 #3 的结论是什么？」');
      const search=node('div',undefined,'workspace-toolbar');
      const query=U.field(search,'项目内全文检索','query','','search');
      query.maxLength=300;
      const results=node('div');
      search.append(U.button('检索',async()=>{
        const data=await U.api(base+'/search',{query:query.value.trim(),project:pid});
        if(!live())return;
        results.replaceChildren();
        for(const row of data.items){
          results.append(node('h3','#'+row.id+' '+row.name+' · '+row.location),node('pre',row.body,'preview-text'));
        }
        if(!data.items.length)U.empty(results,'没有匹配的原文片段。');
      },{disabled:!enabled}));
      list.append(search,results);
      for(const f of view.items){
        const detail=[statuses[f.status],(f.size/1024).toFixed(1)+' KiB',f.expires?'到期 '+U.stamp(f.expires):'长期保存',
          f.progress?'已索引 '+f.progress+' 段':'',f.info].filter(Boolean).join(' · ');
        const row=U.row('#'+f.id+' '+f.name,detail);
        const action=async (name,extra={})=>{
          await U.api(base+'/'+f.id,{version:f.version,action:name,...extra});
          if(live())await load();
        };
        if(enabled){
          row.actions.append(U.button('预览',()=>preview(f),{disabled:f.status!=='ready'}),
            U.link('下载','/api/workspace/'+base+'/'+f.id+'/download?version='+f.version),
            U.button('重新解析',()=>action('parse'),{disabled:f.status==='running'}));
          if(f.expires)row.actions.append(U.button('长期保存',()=>confirm('将此文件长期保存在「'+title+'」？')&&action('save')));
          if(choices.length>1)row.actions.append(U.button('移动',()=>{
            const d=U.dialog('移动「'+f.name+'」');
            const target=U.select(d.body,'目标项目','target',choices.filter(x=>x[0]!==String(pid)));
            d.footer.append(U.button('确认移动',async()=>{await action('move',{project:Number(target.value)});d.element.close();},{primary:true}));
          }));
        }
        row.actions.append(U.button('删除',()=>confirm('删除文件、原文片段和向量索引？')&&action('delete',{confirmed:true}),{danger:true}));
        list.append(row.element);
      }
      if(!view.items.length)U.empty(list,'当前项目还没有文件。');
      if(offset||view.total>30){
        const nav=controls();
        nav.append(U.button('上一页',()=>{offset-=30;return load();},{disabled:!offset}),
          U.button('下一页',()=>{offset+=30;return load();},{disabled:offset+30>=view.total}));
        list.append(nav);
      }
      const facts=U.card('人物与设备','来自结构化私人记忆。确认新值后，旧记录保留在历史中，不再注入会话。');
      const buttons=controls();
      buttons.append(U.link('管理私人记忆','#global/private-memory'),U.button('记一条关系',()=>{
        const d=U.dialog('新增关系 · '+title),form=node('div',undefined,'workspace-form');
        const subject=U.field(form,'人物、设备或项目','subject');
        const attr=U.select(form,'属性','attribute',['显卡','处理器','内存','显存','硬盘','操作系统','设备','模型','框架','版本','用途','主人','负责人','所属项目','研究方向','职业','关系'].map(x=>[x,x]));
        const value=U.field(form,'当前值','value');
        d.body.append(form);
        d.footer.append(U.button('确认记录',async()=>{
          if(!subject.value.trim()||!value.value.trim())throw Error('请填写对象和当前值。');
          await U.api('agent/memory/records',{action:'create',project:pid,kind:'semantic',text:subject.value.trim()+'的'+attr.value+'是'+value.value.trim()});
          d.element.close();await load();
        },{primary:true}));
      },{disabled:!enabled}));
      facts.append(buttons);
      for(const item of view.facts){
        const row=U.row(item.subject+' · '+item.attribute+' → '+item.value,
          [item.category,origins[item.origin],'可信度 '+Math.round(100*item.confidence)+'%',U.stamp(item.since),
            item.status==='pending'?'待核对':item.status==='candidate'?'待补充证据':item.status==='invalid'?'失效于 '+U.stamp(item.until_at):'当前有效',
            item.successor?'新记录 #'+item.successor:''].filter(Boolean).join(' · '));
        row.main.append(local('依据 #'+item.memory+' · '+item.text));
        const update=async action=>{await U.api('agent/memory/records',{action,item:item.memory,version:item.version,project:pid});await load();};
        if(['pending','candidate'].includes(item.status))row.actions.append(U.button('确认采用',()=>confirm('确认采用该值并将冲突的旧记录失效？')&&update('confirm')));
        row.actions.append(U.button('遗忘',()=>confirm('删除这条私人记忆及关联关系？')&&update('forget'),{danger:true}));
        facts.append(row.element);
      }
      if(!view.facts.length)U.empty(facts,'还没有关联，可私聊发送「记住家庭服务器的显卡是 4090」。');
      const related=U.card('项目动态','最近 5 条记忆、任务和报告');
      related.append(U.link('任务中心','#global/agent/jobs'),U.link('研究报告','#global/agent/reports'));
      for(const m of view.memories)related.append(local('记忆 #'+m.id+' · '+m.text));
      for(const j of view.jobs)related.append(local('任务 #'+j.id+' · '+j.title));
      for(const r of view.reports)related.append(local('报告 · '+r.title));
      root.replaceChildren(intro,uploads,list,facts,related);
    }
    await load();
  }
  return {render};
})();
