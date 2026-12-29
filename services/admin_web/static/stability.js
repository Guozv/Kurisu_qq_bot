"use strict";
window.KurisuStability = (() => {
  const U=window.KurisuUI;
  const labels={private:'主人私聊',group:'群聊提问',auto:'主动接话',research:'研究与委托',patrol:'巡查与监控',
    other:'其他',briefing:'简报',mail:'邮件',mail_read:'邮件查询',report:'报告与进度',file:'文件',
    auth:'授权',quota:'额度不足',rate_limit:'限流',connect:'建连失败',certificate:'证书校验',timeout:'超时',
    provider:'服务拒绝',unknown:'中断或未知',offline:'网关未连接',revoked:'权限变化',no_receipt:'缺少回执',
    rejected:'明确拒绝',adapter:'适配器错误',cancelled:'取消',empty:'空回复',
    failed:'失败',pending:'排队',sending:'发送中',generated:'待发送',partial:'部分确认',sent:'已确认',
    uncertain:'结果不明',retry:'发送前重试',duplicates:'拦截重复',expired:'已过期',brief:'摘要',detail:'全文',
    fallback:'纯文字',artifact:'文件'};
  const describe=x=>Object.entries(x).filter(([,n])=>n).map(([k,n])=>(labels[k]||'其他')+' '+n).join(' · ');
  function network(card,data){
    if(!data.network.length)U.empty(card,'暂无分业务样本，升级后开始统计。');
    for(const r of data.network){
      const t=r.timing;
      const line=(key,name)=>t[key]?name+' '+t[key].p50+' / '+t[key].p95+' ms':'';
      const row=U.row(labels[r.source]+' · 成功 '+r.success+' / '+r.total+' · 复用 '+(100*r.reused/r.total).toFixed(1)+'%',
        [line('tcp_ms','TCP'),line('tls_ms','TLS'),line('first_ms','首包'),line('total_ms','完整请求')].filter(Boolean).join(' · '));
      if(describe(r.errors))row.main.append(U.node('p',describe(r.errors),'muted'));
      card.append(row.element);
    }
  }
  function notifications(card,data,reload){
    card.append(U.row('私聊与群聊回复',describe(data.chat.counts)||'暂无记录').element);
    if(describe(data.chat.errors))card.append(U.node('p',describe(data.chat.errors),'muted'));
    for(const [key,values] of Object.entries(data.outbox.totals)){
      card.append(U.row(labels[key],describe(values)).element);
    }
    for(const r of data.outbox.issues){
      const row=U.row(labels[r.kind]+' · '+labels[r.part]+' #'+r.id,U.stamp(r.at)+' · '+labels[r.status]);
      for(const [action,text] of [['received','已收到'],['retry','确认未收到，补发']]){
        row.actions.append(U.button(text,async()=>{
          if(!confirm('已在 QQ 核对这条投递 #'+r.id+'？'+(action==='retry'?'原件若已送达，补发会产生重复。':'确认后将继续后续投递。')))return;
          const buttons=row.actions.querySelectorAll('button');
          buttons.forEach(b=>b.disabled=true);
          try{
            await U.api('agent/digest/delivery/'+r.id,{action,confirmed:true,status:r.status,attempts:r.attempts});
            U.notice(action==='retry'?'已重新排队。':'已登记收到。');
          }catch(e){U.notice(e.message,true);}
          finally{reload();}
        },{danger:action==='retry'}));
      }
      card.append(row.element);
    }
  }
  function mount(root,kind,live){
    const net=kind==='network';
    const block=U.node('div');
    root.append(block);
    let seq=0;
    async function load(hours){
      const request=++seq;
      try{
        const data=await U.api('agent/stability?hours='+hours);
        if(!live()||!block.isConnected||seq!==request)return;
        const card=U.card(net?'GPT 分业务表现':'QQ 投递与核对',net?
          '展示各阶段的中位数 / P95。连接复用时无需重新握手。':
          '按投递分段统计，仅可补发仍有效的持久通知。未确认送达的聊天正文不会保存。');
        const bar=U.node('div',undefined,'control-actions');
        for(const h of [24,168])bar.append(U.button(h===24?'近 24 小时':'近 7 天',()=>load(h),{primary:hours===h}));
        card.append(bar);
        (net?network:notifications)(card,data,()=>load(hours));
        block.replaceChildren(card);
      }catch(e){if(live()&&seq===request)block.replaceChildren(U.node('p','统计暂不可用，请刷新重试。','muted'));}
    }
    return load(24);
  }
  return {mount};
})();
