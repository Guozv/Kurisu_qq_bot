"use strict";
window.KurisuReasoning = (() => {
  const U = window.KurisuUI;
  const levels = [['low','Low'],['medium','Medium'],['high','High'],['xhigh','XHigh'],['max','Max']];
  const modes = [['smart','智能分级'],['original','原有模式'],['fixed','固定档位']];
  const labels = {question:'求问', casual:'闲聊', operation:'操作'};
  const routes = {ordinary:'普通档回答',tool:'模型申请升档',explicit:'明确分析',image:'图片分析',
    followup:'延续追问',fixed:'固定档位',original:'原有模式'};
  const rate = (x,n) => n ? (100*x/n).toFixed(1)+'%' : '暂无样本';

  function settings(config, custom, group, audience, save) {
    const card = U.card('GPT 推理策略', (audience==='default' ? '设置全局默认值。' : custom ? '已单独设置。' : '当前跟随全局默认值。')+
      '只影响 GPT 聊天。明确分析可直接使用求问档，其他消息由模型决定是否升档。');
    const form = U.node('div',undefined,'workspace-form');
    const mode = U.select(form,'推理模式','mode',modes,config.mode);
    const fields = {};
    for(const [key,label] of Object.entries({casual:'普通闲聊',deep:'实质求问',automatic:'主动接话',fixed:'固定推理档位'})){
      fields[key] = U.select(form,label,key,levels,config[key]);
    }
    const seconds = U.field(form,'总等待上限（60 至 300 秒）','seconds',config.seconds,'number');
    seconds.min = 60;
    seconds.max = 300;
    const note = U.node('p','使用原有的直接提问与主动接话设置，最多等待 300 秒。','muted');
    function update() {
      for(const [key,el] of Object.entries(fields)) {
        el.parentNode.hidden = (key==='fixed' ? mode.value!=='fixed' : mode.value!=='smart') ||
          (audience==='private' && key==='automatic');
      }
      seconds.parentNode.hidden = mode.value==='original';
      note.hidden = mode.value!=='original';
    }
    mode.onchange = update;
    update();
    const actions=U.node('div',undefined,'control-actions');
    actions.append(U.button('保存推理设置',async()=>{
      if(mode.value!=='original' && !seconds.reportValidity())return;
      const body={mode:mode.value,seconds:mode.value==='original'?config.seconds:Number(seconds.value)};
      for(const [key,el] of Object.entries(fields))body[key]=el.value;
      if(audience==='private')body.automatic=body.casual;
      await save(body);
    },{primary:true}),U.button(audience==='default'?'恢复推荐设置':'跟随全局默认值',()=>save({reset:true})),
      U.link('调整进度提示时间',group?'#group/'+group+'/runtime':'#global/runtime'));
    card.append(form,note,actions);
    return card;
  }

  function summary(data, audience, correct) {
    const note = audience==='default' ? '仅汇总已授权群。主人私聊单独显示。' :
      '统计只包含调用行为，按时间找到需要纠正的轮次。';
    const card=U.card('最近七天',note+'重试计入接口尝试次数，缺少用量的请求不计入 Token 合计。');
    const s=data.stats;
    card.append(U.node('p','共 '+s.turns+' 轮 · '+s.requests+' 次模型请求 · '+s.attempts+' 次接口尝试'),
      U.node('p',Object.entries(labels).map(([k,v])=>v+' '+(s.intents[k]||0)).join(' · ')),
      U.node('p','模型申请升档 '+s.upgrades+' 次 · 完成回答 '+s.upgraded_ok+' 次 · 成功率 '+
        rate(s.upgraded_ok,s.upgrades)+' · 已纠正 '+s.corrections+' 条'));
    for(const g of s.levels){
      const tokens = g.samples ? '输入 '+g.input+' / 输出 '+g.output+' Token（'+g.samples+' 次有用量）' : 'Token 用量未上报';
      const row=U.row(g.effort+' · '+g.count+' 次 · '+rate(g.count,s.attempts),
        '平均 '+g.average_ms+' ms · P95 '+g.p95_ms+' ms · 失败 '+g.failed+' 次 · 降档 '+g.fallback+' 次');
      row.main.append(U.node('p',tokens));
      card.append(row.element);
    }
    if(s.recent.length){
      const details=U.node('details');
      details.append(U.node('summary','查看最近分类与纠正记录'),U.node('p',
        '保留最近 40 条。纠正仅作离线评测参考，不修改系统提示词。','muted'));
      for(const row of s.recent){
        const item=U.row(U.stamp(row.at)+' · '+labels[row.intent]+(row.correction?' → '+labels[row.correction]:''),
          (row.automatic?'主动接话 · ':'')+routes[row.route]+' · '+row.effort+' · '+row.millis+' ms'+(row.completed?'':' · 未完成'));
        for(const [key,value] of Object.entries(labels)){
          if(key!==row.intent && key!==row.correction)item.actions.append(U.button('标为'+value,()=>correct(row.id,key)));
        }
        if(row.correction)item.actions.append(U.button('撤销纠正',()=>correct(row.id,null)));
        details.append(item.element);
      }
      card.append(details);
    }
    return card;
  }

  function blindReview(parent, batch, live, reload) {
    const scopes={private:'主人私聊',group:'群聊直接发问或互动',auto:'群内未 @，考虑主动接话'};
    const contexts={plain:'普通文字',image:'附有图片',follow:'同一人刚得到问题解答',quote:'引用机器人的回复'};
    const card=U.card('意图盲标','按你的理解判断机器人该如何回应。样本为合成文本，仅用于离线评测。选择自动保存，可随时退出。');
    card.append(U.node('p','闲聊包括调侃和群友互问。求问指向机器人寻求解答、分析或建议。操作指提醒、日程或任务管理。','muted'));
    const progress=U.node('p'), question=U.node('div'), navigation=U.node('div',undefined,'control-actions');
    progress.setAttribute('aria-live','polite');
    question.setAttribute('aria-live','polite');
    card.append(progress,question,navigation);
    parent.replaceChildren(card);
    const {items}=batch;
    let index=Math.max(0,items.findIndex(x=>!x.choice)),busy=false;
    function nextOpen(){
      for(let delta=1;delta<=items.length;delta++){
        const n=(index+delta)%items.length;
        if(!items[n].choice)return n;
      }
      return index;
    }
    async function save(choice) {
      if(busy)return;
      busy=true;
      const wasEmpty=!items[index].choice;
      try{
        const result=await U.api('reasoning/review/items',{version:batch.version,revision:batch.revision,index,choice});
        if(!live())return;
        items[index].choice=choice;
        Object.assign(batch,result);
        if(wasEmpty&&choice)index=nextOpen();
      }finally{
        busy=false;
        if(live())show();
      }
    }
    function go(target){
      if(!busy&&target>=0&&target<items.length){index=target;show();}
    }
    function show(){
      const item=items[index], complete=batch.done===items.length;
      progress.textContent='已标注 '+batch.done+' / '+items.length+(complete?' · 全部完成':'');
      const choices=U.node('div',undefined,'control-actions');
      question.replaceChildren(
        U.node('p','第 '+(index+1)+' 条 · '+scopes[item.scope]+' · '+contexts[item.context],'muted'),
        U.node('p',item.text,'preview-text'),
        U.node('p',item.choice?'你的选择为「'+labels[item.choice]+'」，可以修改。':'请选择这条消息的意图。'),
        choices);
      for(const [key,label] of Object.entries(labels)){
        const b=U.button(label,()=>save(key),{primary:key===item.choice});
        b.setAttribute('aria-pressed',String(key===item.choice));
        choices.append(b);
      }
      if(item.choice)choices.append(U.button('撤销本条',()=>save(null)));
      navigation.replaceChildren(
        U.button('上一条',()=>go(index-1),{disabled:index===0}),
        U.button('下一条',()=>go(index+1),{disabled:index===items.length-1}),
        U.button('重新加载进度',()=>busy?undefined:reload()));
      if(complete){
        navigation.prepend(U.button('导出 labels.json',async()=>{
          const answers=await U.api('reasoning/review/labels.json?version='+batch.version+'&revision='+batch.revision);
          if(!live())return;
          const url=URL.createObjectURL(new Blob([JSON.stringify(answers,null,2)],{type:'application/json'}));
          const link=U.link('下载标注',url);
          link.download='labels.json';
          link.click();
          setTimeout(()=>URL.revokeObjectURL(url),10000);
        },{primary:true}));
      }else{
        navigation.append(U.button('下一条未标',()=>go(nextOpen()),{disabled:nextOpen()===index}));
      }
    }
    show();
  }

  async function render(root,data,route,token) {
    let audience=route.group||'default', generation=0;
    const tabs=U.node('div',undefined,'control-actions'), body=U.node('div');
    root.append(tabs,body);
    async function refresh(next) {
      audience=next;
      const current=++generation;
      body.replaceChildren(U.node('p','正在加载推理设置…','muted'));
      if (!route.group)tabs.replaceChildren(...[['default','全局默认'],['private','主人私聊'],['review','人工盲标']].map(([key,label])=>
        U.button(label,()=>refresh(key),{primary:key===next})));
      if(next==='review'){
        const batch=await U.api('reasoning/review/items');
        const active=()=>U.live(token)&&current===generation;
        if(active())blindReview(body,batch,active,()=>refresh(next));
        return;
      }
      const path='reasoning/'+next;
      const response=await U.api(path);
      if(!U.live(token)||current!==generation)return;
      async function save(values,extra='') {
        await U.api(path+extra,values);
        if(!U.live(token)||current!==generation)return;
        U.notice(extra?'已更新纠正记录。':'推理策略已保存。');
        await refresh(next);
      }
      body.replaceChildren(settings(response.config,response.overridden,route.group,audience,save),
        summary(response,next,(id,intent)=>save({id,intent},'/correction')));
    }
    await refresh(audience);
  }
  return {render};
})();
