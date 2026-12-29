"use strict";
window.KurisuReasoning = (() => {
  const U = window.KurisuUI;
  const levels = [['low','Low'],['medium','Medium'],['high','High'],['xhigh','XHigh'],['max','Max']];
  const modes = [['smart','智能分级'],['original','原有模式'],['fixed','固定档位']];
  const labels = {question:'求问', casual:'闲聊', operation:'操作'};
  const routes = {agent:'个人助手',local:'本地操作',ordinary:'普通档回答',tool:'模型申请升档',explicit:'明确分析',image:'图片分析',
    followup:'延续追问',fixed:'固定档位',original:'原有模式'};
  const rate = (x,n) => n ? (100*x/n).toFixed(1)+'%' : '暂无样本';

  function settings(config, custom, group, audience, save) {
    const card = U.card('GPT 推理策略', (audience==='default' ? '设置全局默认值。' : custom ? '已单独设置。' : '当前跟随全局默认值。')+
      (audience==='private' ? '各档位均由个人助手处理私聊。智能分级下，短问和闲聊从闲聊档开始，明确分析和看图排错可直接使用求问档。' :
        '只影响 GPT 聊天。明确分析可直接使用求问档，其他消息由模型决定是否升档。'));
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

  const scopes={private:'主人私聊',group:'群聊直接互动',auto:'群内主动接话'};
  const contexts={plain:'普通文字',image:'附有图片',follow:'同一人刚得到问题解答',quote:'引用机器人回复'};
  const choices={question:'应当深度思考',casual:'普通闲聊即可',operation:'这是操作指令'};
  const predictions={...labels,failed:'回放失败',skipped:'已跳过'};
  const bar=()=>U.node('div',undefined,'control-actions');

  function correctionRow(row, correct) {
    const who = row.audience==='private'?'主人私聊':'群 '+row.audience;
    const label=labels[row.intent]+(row.correction?' → '+labels[row.correction]:'');
    const item=U.row(who+' · '+label,[U.stamp(row.at),row.automatic?'主动接话':'',
      routes[row.route],row.effort,row.millis!=null?row.millis+' ms':'',
      row.completed!=null&&!row.completed?'未完成':''].filter(Boolean).join(' · '));
    const actions=bar();
    for(const [key,name] of Object.entries(choices)){
      if(key!==row.intent && key!==row.correction)actions.append(U.button(name,()=>correct(row,key)));
    }
    if(row.correction)actions.append(U.button('撤销纠正',()=>correct(row,null)));
    item.actions.remove();
    item.main.append(actions);
    return item.element;
  }

  function summary(data, audience, correct, expanded) {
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
      details.open=expanded;
      details.append(U.node('summary','查看最近分类与纠正记录'),U.node('p',
        '显示最近 40 轮。纠正记录单独保存，不保存聊天正文，也不会直接改变推理策略。','muted'));
      for(const row of s.recent)details.append(correctionRow({...row,audience},correct));
      card.append(details);
    }
    return card;
  }

  function evaluation(batch,live) {
    const card=U.card('小样本评测','只评测你已标注的合成样本，题库预标注不参与评分。结果仅作参考，不自动切换群聊档位。');
    const r=batch.report;
    const pct=n=>n==null?'—':(100*n).toFixed(1)+'%';
    const ms=n=>n==null?'—':Math.round(n)+' ms';
    if(r){
      const grid=U.node('div',undefined,'agent-grid');
      for(const [name,val] of [['回放样本',r.samples],['求问召回率',pct(r.recall)],
        ['闲聊误升档率',pct(r.casual_false_upgrade_rate)],['操作识别率',pct(r.operation_accuracy)]]){
        const tile=U.node('div',undefined,'agent-tile');
        tile.append(U.node('span',name),U.node('strong',String(val)));
        grid.append(tile);
      }
      card.append(grid,U.node('p',U.stamp(r.at)+' · '+r.model+' · '+
        Object.entries(labels).map(([key,name])=>name+' '+(r.labels[key]||0)).join(' / '),'muted'),
        U.node('p','规则直达 '+r.shortcut_count+' 条 · 模型调用 '+r.model_calls+' 次 · 失败 '+r.failed+' 条 · 跳过 '+r.skipped+' 条'),
        U.node('p','模型耗时中位数 '+ms(r.model_p50_ms)+' · P95 '+ms(r.model_p95_ms),'muted'));
      if(r.errors.length){
        const details=U.node('details');
        details.append(U.node('summary','查看误判与未完成项（'+r.errors.length+'）'));
        for(const err of r.errors){
          const row=U.row(err.text,[scopes[err.scope],contexts[err.context],routes[err.route]].filter(Boolean).join(' · '));
          row.actions.remove();
          row.main.append(U.node('p','你的标注「'+labels[err.expected]+'」 · 回放结果「'+predictions[err.predicted]+'」'),
            U.node('p',err.reason,'muted'));
          details.append(row.element);
        }
        card.append(details);
      }else card.append(U.node('p','此次回放没有记录到误判。'));
    }else{
      card.append(U.node('p',batch.done?'当前标注尚无对应的模型回放结果。':'暂时没有人工标注。可以直接使用下方的日常纠错。'));
    }
    const actions=bar();
    actions.append(U.node('span','已保存 '+batch.done+' 条人工标注','muted'));
    if(batch.done)actions.append(U.button('导出 labels.json',async()=>{
      const answers=await U.api('reasoning/review/labels.json?partial=true&version='+batch.version+'&revision='+batch.revision);
      if(!live())return;
      const url=URL.createObjectURL(new Blob([JSON.stringify(answers,null,2)],{type:'application/json'}));
      const link=U.link('下载标注',url);
      link.download='labels.json';
      link.click();
      setTimeout(()=>URL.revokeObjectURL(url),10000);
    }));
    card.append(actions);
    return card;
  }

  function corrections(parent,history,live) {
    const card=U.card('日常纠错','按北京时间找到目标轮次。只保存分类和调用信息，不记录聊天正文。你可以随时撤销，纠错不会直接改变推理策略。');
    parent.replaceChildren(card);
    let seq=0,offset=0;
    async function reload(next){
      const revision=++seq;
      const fresh=await U.api('reasoning/review/corrections?offset='+next);
      if(!live()||revision!==seq)return;
      if(next>0&&!fresh.recent.length)return reload(Math.max(0,next-40));
      offset=next;
      show(fresh);
    }
    async function correct(row,intent){
      await U.api('reasoning/'+row.audience+'/correction',{id:row.id,intent});
      if(!live())return;
      U.notice(intent?'已保存纠正记录。':'已撤销纠正。');
      await reload(row.correction?offset:0);
    }
    const list=U.node('div');
    card.append(list);
    function show(data){
      list.replaceChildren(U.node('h3','主人私聊 · 最近分类'));
      if(!data.recent_turns.length)list.append(U.node('p','最近七天没有其他私聊轮次。','muted'));
      for(const row of data.recent_turns.slice(0,2))list.append(correctionRow(row,correct));
      if(data.recent_turns.length>2){
        const more=U.node('details');
        more.append(U.node('summary','查看其他私聊轮次'));
        for(const row of data.recent_turns.slice(2))more.append(correctionRow(row,correct));
        list.append(more);
      }
      list.append(U.node('h3','已保存的纠正（'+data.total+'）'));
      if(!data.total){
        list.append(U.node('p','群聊可在对应群的「推理分级」中纠正。','muted'));
        return;
      }
      list.append(U.node('p',data.patterns.map(p=>labels[p.intent]+' → '+labels[p.correction]+' '+p.count+' 次').join(' · '),'muted'));
      const records=U.node('details');
      records.open=data.total<=3||offset>0;
      records.append(U.node('summary','查看纠正记录'));
      for(const row of data.recent)records.append(correctionRow(row,correct));
      list.append(records);
      if(offset||data.total>data.recent.length){
        const nav=bar();
        nav.append(U.button('上一页',()=>reload(offset-40),{disabled:!offset}),
          U.button('下一页',()=>reload(offset+40),{disabled:offset+data.recent.length>=data.total}));
        records.append(nav);
      }
    }
    show(history);
  }

  function optionalDeck(parent,batch,live,reload,changed,expanded) {
    const deck=U.node('details'),card=U.card();
    deck.open=expanded;
    deck.append(U.node('summary','查看标注与备用题库（可选）'),U.node('p',
      '只在需要时修改。选择会自动保存，原评测报告需重新回放后更新。','muted'),
      U.node('p','闲聊包括调侃和群友互问。求问指向机器人寻求解答、分析或建议。操作指提醒、日程或任务管理。','muted'));
    const question=U.node('div'),navigation=bar();
    question.setAttribute('aria-live','polite');
    deck.append(question,navigation);
    card.append(deck);
    parent.append(card);
    const {items}=batch;
    let index=Math.max(0,items.findIndex(x=>x.choice)),busy=false;
    function next(marked){
      for(let delta=1;delta<items.length;delta++){
        const n=(index+delta)%items.length;
        if(Boolean(items[n].choice)===marked)return n;
      }
      return index;
    }
    async function save(choice) {
      if(busy||items[index].choice===choice)return;
      busy=true;
      try{
        const result=await U.api('reasoning/review/items',{version:batch.version,revision:batch.revision,index,choice});
        if(!live())return;
        items[index].choice=choice;
        Object.assign(batch,result,{report:null});
        changed();
        show();
      }finally{busy=false;}
    }
    function go(target){
      if(!busy&&target>=0&&target<items.length){index=target;show();}
    }
    function show(){
      const item=items[index];
      const answers=bar();
      question.replaceChildren(
        U.node('p','第 '+(index+1)+' 条 · '+scopes[item.scope]+' · '+contexts[item.context],'muted'),
        U.node('p',item.text,'preview-text'),
        U.node('p',item.choice?'你的选择为「'+labels[item.choice]+'」，可以修改。':'这条样本尚未标注。'),
        answers);
      for(const [key,label] of Object.entries(labels)){
        const button=U.button(label,()=>save(key),{primary:key===item.choice});
        button.setAttribute('aria-pressed',String(key===item.choice));
        answers.append(button);
      }
      if(item.choice)answers.append(U.button('撤销本条',()=>save(null)));
      navigation.replaceChildren(
        U.button('上一条',()=>go(index-1),{disabled:index===0}),
        U.button('下一条',()=>go(index+1),{disabled:index===items.length-1}),
        U.button('下一条已标',()=>go(next(true)),{disabled:next(true)===index}),
        U.button('下一条未标',()=>go(next(false)),{disabled:next(false)===index}),
        U.button('重新加载进度',()=>busy?undefined:reload()));
    }
    show();
  }

  async function render(root,data,route,token) {
    let audience=route.group||(route.page==='review'?'review':'default'), generation=0;
    const tabs=U.node('div',undefined,'control-actions'), body=U.node('div');
    root.append(tabs,body);
    async function refresh(next,expanded=false) {
      audience=next;
      const current=++generation;
      body.replaceChildren(U.node('p','正在加载推理设置…','muted'));
      if (!route.group)tabs.replaceChildren(...[['default','全局默认'],['private','主人私聊'],['review','分类评测与纠错']].map(([key,label])=>
        U.button(label,()=>refresh(key),{primary:key===next})));
      if(next==='review'){
        const [batch,history]=await Promise.all([U.api('reasoning/review/items'),U.api('reasoning/review/corrections')]);
        const active=()=>U.live(token)&&current===generation;
        if(!active())return;
        const results=U.node('div'),daily=U.node('div');
        body.replaceChildren(results,daily);
        const update=()=>results.replaceChildren(evaluation(batch,active));
        update();
        corrections(daily,history,active);
        optionalDeck(body,batch,active,()=>refresh(next,true),update,expanded);
        return;
      }
      const path='reasoning/'+next;
      const response=await U.api(path);
      if(!U.live(token)||current!==generation)return;
      async function save(values,extra='') {
        await U.api(path+extra,values);
        if(!U.live(token)||current!==generation)return;
        U.notice(extra?'已更新纠正记录。':'推理策略已保存。');
        await refresh(next,Boolean(extra));
      }
      body.replaceChildren(settings(response.config,response.overridden,route.group,audience,save),
        summary(response,next,(row,intent)=>save({id:row.id,intent},'/correction'),expanded));
    }
    await refresh(audience);
  }
  return {render};
})();
