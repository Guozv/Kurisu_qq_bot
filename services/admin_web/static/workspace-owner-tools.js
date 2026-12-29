"use strict";
window.KurisuOwnerTools=(()=>{
  const U=window.KurisuUI;
  const api=(path='',body)=>U.api('agent/tools'+path,body);
  const types={web:'公开网络只读',private:'本机只读',sandbox:'断网计算'};
  const status={healthy:'健康',running:'运行中',unhealthy:'异常',starting:'启动中',paused:'暂停',
    restarting:'重启中',exited:'已停止',unknown:'状态未知'};
  async function render(root,live) {
    let generation=0;
    async function refresh(){
      const seq=++generation;
      const info=await api();
      if(!live()||seq!==generation)return;
      const switches=U.card('工具与权限','仅主人私聊可用。外部查询只使用当前明确指定的公开目标。');
      switches.append(U.button('刷新工具状态',refresh));
      if(info.execution)switches.append(U.toggle('GPT 规划与多步执行',info.execution.enabled,async enabled=>{
        await api('/execution',{enabled,revision:info.execution.revision});
        await refresh();
      },'关闭后，个人助手会停止私聊问答、看图和多步委托。重新开启即可恢复问答。群聊不受影响。'));
      for(const tool of info.tools) {
        const active=tool.enabled&&!tool.available?' · 依赖功能已停用':'';
        const control=U.toggle(tool.label,tool.enabled,async value=>{
          await api('',{key:tool.key,enabled:value,revision:info.revision});
          await refresh();
          U.notice('已更新工具权限。');
        },types[tool.access]+' · '+tool.seconds+' 秒 · '+tool.result+active);
        switches.append(control);
      }
      switches.append(U.node('p','断网 Python 计算 · '+(info.sandbox?'已检测到本地套接字':'尚未连接')+'。单次最多 60 秒，输入不超过 20 MiB。','muted'));
      const outputs=U.card('计算结果','PDF 摘选与沙箱结果最多保留 24 小时。源文件过期或删除后不可下载，已投递到 QQ 的副本由你保管。');
      if(!info.files.length)U.empty(outputs,'暂时没有结果。可以在私聊中说「用 Python 分析文件 #1，画一张柱状图」。');
      for(const file of info.files){
        const row=U.row(file.name,Math.ceil(file.bytes/1024)+' KiB · '+U.stamp(file.expires)+' 到期');
        if(file.delivery){
          const labels={pending:'等待投递',sending:'正在发送',sent:'QQ 已确认',uncertain:'回执不明，请核对 QQ',failed:'发送失败，可直接下载',expired:'已到期',cancelled:'已取消'};
          row.actions.append(U.badge(file.delivery.pages.length+' 页 · '+(labels[file.delivery.status]||'待核对'),file.delivery.status==='sent'));
        }
        const a=U.button('下载',async()=>{
          const blob=await (await request('/api/workspace/agent/tools/files/'+file.id)).blob();
          if(!live())return;
          const url=URL.createObjectURL(blob);
          const link=U.link('下载计算结果',url);
          link.download=file.name;
          link.click();
          setTimeout(()=>URL.revokeObjectURL(url),10000);
        });
        row.actions.append(a,U.button('删除',async()=>{
          if(!confirm('删除生成的文件「'+file.name+'」？'))return;
          await api('/files/'+file.id+'/delete',{confirm:true});await refresh();
        },{danger:true}));outputs.append(row.element);
      }
      const health=U.card('服务健康','最近一次调用结果只反映该次请求。容器状态通过本机受限服务读取。');
      const h=info.health;
      if(h.backlog){
        health.append(U.node('p','待运行 '+h.backlog.waiting+' · 执行中 '+h.backlog.running+' · 待投递 '+h.backlog.delivery));
        for(const [key,name] of [['gpt','GPT'],['qwen','Qwen'],['deepseek','DeepSeek']]){
          const sample=h.last_24h[key];
          health.append(U.row(name,sample?U.stamp(sample.at)+' · '+(sample.ok?'成功':'失败')+' · '+sample.ms+' ms':'近 24 小时暂无记录').element);
        }
        if(!Object.keys(h.containers).length)U.empty(health,'容器信息暂时不可用。');
        for(const [name,state] of Object.entries(h.containers))health.append(U.row(name,status[state]||'未报告').element);
      }else U.empty(health,'服务健康查询已关闭。');
      root.replaceChildren(switches,outputs,health);
    }
    await refresh();
  }
  return {render};
})();
