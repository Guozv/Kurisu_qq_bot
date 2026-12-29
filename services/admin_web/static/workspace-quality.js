"use strict";
window.KurisuQuality=(()=>{
  const U=window.KurisuUI;
  const types={casual:'闲聊',question:'求问',operation:'操作',research:'研究'};
  const categories={depth:'深度反馈',report:'报告格式',reply:'回复偏好',quiet:'提醒方式',source:'来源反馈'};
  const routes={agent:'个人助手',explicit:'明确提问',image:'图片分析',ordinary:'普通档',followup:'继续追问',tool:'工具升档',fixed:'固定档位',original:'原有模式'};
  const pct=v=>v==null?'—':(100*v).toFixed(1)+'%';
  const note=(box,t)=>box.append(U.node('p',t,'muted'));

  function weekly(box,data){
    const n=data.completed;
    const grid=U.node('div',undefined,'agent-grid');
    for(const [name,value] of [['已结束的任务轮次',n],['任务成功率',pct(data.rate)],['私聊分级轮次',data.turns],
      ['已记录的纠错',data.patterns.reduce((total,p)=>total+p.count,0)]]){
      const tile=U.node('div',undefined,'agent-tile');
      tile.append(U.node('span',name),U.node('strong',String(value)));
      grid.append(tile);
    }
    box.append(grid);
    if(data.failed_by_reason.length)note(box,'失败原因 · '+data.failed_by_reason.map(v=>v.reason+' '+v.count+' 次').join('，'));
    if(data.patterns.length)for(const entry of data.patterns){
      const line=U.row((types[entry.intent]||'其他')+' → '+(types[entry.correction]||'其他'),
        (routes[entry.route]||'其他路径')+' · '+entry.count+' 次');
      line.actions.remove();
      box.append(line.element);
    }
    const votes=Object.entries(data.votes);
    if(votes.length)note(box,'已生效的反馈 · '+votes.map(([k,v])=>(categories[k]||'其他')+' '+v+' 条').join('，'));
    if(!n&&!data.turns&&!votes.length)note(box,'本周尚无足够数据。');
    for(const line of data.advice)box.append(U.node('p',line));
  }

  async function render(root,data,route,token){
    let page=0,serial=0;
    const path='agent/quality';
    async function update(field,v){
      await U.api(path+'/settings',{[field]:v});
      await refresh();
    }
    async function refresh(){
      const seq=++serial;
      const model=await U.api(path+'?offset='+page);
      if(!U.live(token)||seq!==serial)return;
      root.replaceChildren();
      const summary=U.card('本周质量概览','按北京时间从周一开始统计。任务以实际结束的轮次计数，包含没有新变化的检查。日常纠错不代表所有回答的误判率。');
      weekly(summary,model.current);
      summary.append(U.toggle('每周保存内部统计',model.settings.weekly_quality,v=>update('weekly_quality',v),'在网页查看，不发 QQ，不更改推理策略。'));
      root.append(summary);
      window.KurisuQualityTrends?.render(root,token);
      const test=U.card('小样本评测','只沿用已有人工标注，日常纠错单独汇总。');
      if(model.benchmark){
        const b=model.benchmark;
        note(test,U.stamp(b.at)+' · '+b.samples+' 条 · 求问召回 '+pct(b.recall)+' · 闲聊误升档 '+pct(b.casual_false_upgrade_rate)+' · 操作识别 '+pct(b.operation_accuracy));
      }
      test.append(U.link('查看分类评测与纠错','#global/reasoning/review'));
      root.append(test);
      const log=U.card('个人反馈','可私聊发送「以后报告短一点」「模型故障提醒不用单独发」或「刚才那个问题应该认真分析」。引用一份报告再说「这个来源不太可信」可降低单一来源的优先级。');
      log.append(U.toggle('接受私聊反馈',model.settings.quality,v=>update('quality',v),'关闭时暂停新反馈、报告格式、来源和静默偏好。已明确保存的聊天偏好可在私人记忆单独管理。'));
      for(const item of model.votes){
        const row=U.row(item.label,U.stamp(item.at)+' · '+categories[item.category]);
        row.actions.append(U.button('撤销反馈',async()=>{
          if(!confirm('确定撤销这条反馈？'))return;
          await U.api(path+'/'+item.id+'/undo',{});
          if(!U.live(token))return;
          if(model.votes.length===1)page=Math.max(0,page-40);
          U.notice('已撤销反馈。');await refresh();
        }));
        log.append(row.element);
      }
      if(!model.votes.length)U.empty(log,'还没有保留的反馈。');
      if(model.more||page)log.append(U.button('上一页',()=>{page-=40;return refresh();},{disabled:!page}),U.button('下一页',()=>{page+=40;return refresh();},{disabled:!model.more}));
      root.append(log);
      const previous=U.card('历史周报','按周保留一年。每期反映生成时的状态，之后撤销的反馈不改写历史计数。');
      if(!model.previous.length)U.empty(previous,'暂无历史周报。');
      for(const week of model.previous){
        const section=U.node('details');
        section.append(U.node('summary',U.stamp(week.start).split(' ')[0]+' 至 '+U.stamp(week.end-1).split(' ')[0]));
        section.addEventListener('toggle',()=>{if(section.open&&section.childElementCount===1)weekly(section,week);});
        previous.append(section);
      }
      previous.append(U.button('刷新',refresh));
      root.append(previous);
    }
    await refresh();
  }
  return {render};
})();
