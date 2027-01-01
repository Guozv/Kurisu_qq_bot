"use strict";
window.KurisuQualityTrends = (() => {
  const U = window.KurisuUI;
  const labels = {
    judge:'Qwen 接话', sticker:'Qwen 选表情', url:'Qwen 链接摘要',
    gpt:'GPT 请求', qq:'QQ 投递', agent:'助理任务',
  };
  const reasons = {
    queue_timeout:'排队超时', prepare_error:'请求准备失败', context_limit:'上下文超限', bad_request:'请求参数错误',
    stale:'内容过时', skipped:'已跳过',
    paused:'暂停', busy:'并发已满', privacy:'隐私拦截', blocked:'已拦截', unconfigured:'未配置',
    foreground:'为前台让出资源', input_limit:'输入超限', auth:'授权', certificate:'证书',
    rate_limit:'限流', quota:'额度', provider:'服务商', model:'找不到模型', connect:'连接失败',
    network:'网络异常', server:'服务异常', http:'接口错误', request_too_large:'输入或上下文超限（HTTP 413）', connect_failed:'连接失败',
    timeout:'超时', connect_timeout:'连接超时', first_timeout:'等待正文超时',
    generation_timeout:'生成超时', thinking_limit:'思考耗尽额度', truncated:'输出截断',
    incomplete_stream:'流提前结束', invalid_json:'解码失败', invalid_response:'响应无效',
    bad_shape:'格式错误', empty:'空响应', invalid:'校验失败', candidate:'候选越界',
    unsafe_output:'输出含隐私信息', failed:'失败', uncertain:'回执待核对', generated:'待确认',
    source:'来源异常', service:'服务异常', budget:'预算耗尽', run_limit:'执行上限', unknown:'响应中断',
  };
  const pct = n => n == null ? '—' : n+'%';
  const count = s => s.total ? s.success+' / '+s.total : '暂无样本';
  const note = (box, text) => box.append(U.node('p', text, 'muted'));
  const stamp = v => U.stamp(v);
  const interval = s => stamp(s.start)+' 至 '+stamp(s.end);
  const dateLabel = (at,hour) => new Date(at*1000).toLocaleString('zh-CN', {
    timeZone:'Asia/Shanghai', ...(hour ? {hour:'2-digit',minute:'2-digit',hourCycle:'h23'} :
      {month:'numeric',day:'numeric'}),
  });

  function acceptance(panel,data) {
    const set = data.acceptance;
    if (!data.started) {
      note(panel,'尚未记录上线时间，暂不判断是否达标。');
      return;
    }
    const title = U.node('div',undefined,'hybrid-head');
    title.append(U.node('strong','Qwen 上线观察'),U.badge(set.week_elapsed ? '已满 7 天' :
      set.day_elapsed ? '已满 24 小时' : '未满 24 小时'));
    panel.append(title);
    note(panel,'自 '+stamp(set.since)+' 起，分别累计 100 次真实请求后判断。成功率至少 90%，格式错误率低于 3%，超时率低于 5%。');
    for (const key of ['judge','sticker']) {
      const s = set[key];
      const row = U.row(labels[key]+' · '+s.total+' 次',
        '成功 '+pct(s.rate)+' · 格式错误 '+pct(s.format_rate)+' · 超时 '+pct(s.timeout_rate));
      row.actions.append(U.badge(({pending:'待观察',pass:'达标',fail:'未达标'})[s.status],
        s.status==='pass',s.status==='fail'));
      panel.append(row.element);
    }
  }

  function chart(box,list,key,hourly) {
    const heading = hourly ? '最近 24 小时，每 4 小时一组' : '最近 7 个北京时间自然日，含今天';
    note(box,heading+'。每列显示成功率，空白表示无样本。');
    if (!list.some(w => w[key].total)) {
      U.empty(box,'这段时间没有可用样本。');
      return;
    }
    const make = (name,attrs,value) => {
      const el = document.createElementNS('http://www.w3.org/2000/svg',name);
      for (const [k,v] of Object.entries(attrs)) el.setAttribute(k,String(v));
      if (value!=null) el.textContent=value;
      return el;
    };
    const graph = make('svg',{width:'100%',height:155,viewBox:'0 0 350 144',role:'img',
      'aria-label':labels[key]+'成功率趋势，'+heading});
    const step = 350/list.length;
    graph.append(make('line',{x1:1,x2:349,y1:113,y2:113,stroke:'var(--line)'}));
    const details = U.node('details',undefined,'hybrid-stats');
    details.append(U.node('summary','查看各时段的成功次数和总次数'));
    list.forEach((w,i) => {
      const s = w[key], x = (i+.5)*step, h = s.rate==null ? 0 : 86*s.rate/100;
      const label = dateLabel(w.start,hourly);
      const text = {x,'text-anchor':'middle','font-size':11,fill:'var(--text)'};
      const group = make('g',{});
      group.append(make('title',{},interval(w)+' · '+count(s)+' · '+pct(s.rate)));
      if (s.total) group.append(make('rect',{x:x-13,y:112-h,width:26,height:Math.max(h,1),rx:4,fill:'var(--accent)'}));
      group.append(make('text',{...text,y:106-h},s.rate==null ? '—' : pct(Math.round(s.rate*10)/10)),
        make('text',{...text,y:132},label));
      graph.append(group);
      note(details,interval(w)+' · '+count(s)+' · '+pct(s.rate));
    });
    box.append(graph,details);
  }

  function compare(panel,data) {
    if (!data.before || !data.after) {
      U.empty(panel,'记录上线时间并积累实际请求后可对照。');
      return;
    }
    if (data.comparison_expired) {
      U.empty(panel,'上线前的记录已超过 30 天留存期，暂时无法对照。');
      return;
    }
    note(panel,'版本 '+(data.version||'4.7')+' · 取上线前后相同长度的时段，最多各 7 天。');
    note(panel,'上线前 '+interval(data.before));
    note(panel,'上线后 '+interval(data.after));
    for (const [key,name] of Object.entries(labels)) {
      const a = data.before[key], b = data.after[key];
      const comparable = a.total && b.total && !(key==='qq' && data.delivery_gap);
      const diff = comparable ? Math.round((b.rate-a.rate)*100)/100 : null;
      const r = U.row(name, pct(a.rate)+'（'+count(a)+'） → '+pct(b.rate)+'（'+count(b)+'）');
      r.actions.append(U.badge(diff==null ? '缺少可比样本' : (diff>0?'+':'')+diff+' 个百分点'));
      panel.append(r.element);
    }
    note(panel,'仅比较保留样本的成功率。旧版没有逐次回退结果，历史格式异常也未细分，无法据此计算两项变化。');
    if (data.delivery_gap) note(panel,'上线前的部分 QQ 投递已超出 7 天留存期。');
  }

  function draw(panel,data,period='day',key='judge') {
    panel.replaceChildren(U.node('h2','运行质量与版本对照'));
    note(panel,'北京时间 · 更新于 '+stamp(data.at)+'。范围包括已授权群和主人的私人助理。');
    panel.append(U.segments('统计范围',[['day','最近 24 小时'],['week','最近 7 天'],['compare','版本对照']],
      period, next=>draw(panel,data,next,key)));
    if (period==='compare') {
      compare(panel,data);
    } else {
      const range = data.windows[period];
      const metrics = U.node('dl',undefined,'hybrid-metrics');
      for (const [k,name] of Object.entries(labels)) {
        const tile = U.node('div');
        tile.append(U.node('dt',name),U.node('dd',pct(range[k].rate)),U.node('small',count(range[k]),'muted'));
        metrics.append(tile);
      }
      panel.append(metrics);
      note(panel,'按成功次数 / 实际次数统计。Qwen 含重试，排除合成探测和未发出的任务。QQ 仅统计聊天投递，最多保留 7 天、2,048 条。');
      panel.append(U.segments('查看趋势',Object.entries(labels),key,k=>draw(panel,data,period,k)));
      chart(panel,period==='day' ? data.hours : data.days,key,period==='day');
      const r = range[key];
      if (r.eligible!=null) {
        note(panel,'整体完成率 '+pct(r.completion_rate)+'（'+r.success+' / '+r.eligible+'） · 未发出 '+r.bypassed+
          ' · 实际调用 '+r.total+'（含重试 '+r.retries+'） · 跳过 '+r.skipped+' · 回退 '+r.fallbacks+'（'+pct(r.fallback_rate)+'） · 原模型正常返回率 '+
          pct(r.fallback_success_rate)+'（'+r.fallback_success+' / '+r.fallback_events+'）');
        if (r.retries) note(panel,'重试原因 · '+Object.entries(r.retry_reasons).map(([k,n])=>(reasons[k]||'其他')+' '+n).join(' / '));
        if (r.fallback_gap) note(panel,'部分任务缺少对应的回退记录，成功率只使用有结果的样本。');
      }
      if (key==='gpt' && !data.gpt_available) note(panel,'此版本尚未开始采集 GPT 连接指标。');
      if (key==='gpt' || key==='qq') {
        const target = key==='gpt' ? 'GPT 请求成功率目标为 99%' : 'QQ 聊天投递确认率目标为 99.5%';
        note(panel,target+'。请结合样本量和观察时长判断。');
      }
      const counts = Object.entries(r.reasons).map(([name,n])=>(reasons[name]||'其他')+' '+n);
      if (counts.length) note(panel,'未成功或跳过 · '+counts.join(' / '));
    }
    acceptance(panel,data);
    if(data.controls){
      const options=[
        ['chat_preflight_retry','正文发送前等待重连','仅在尚未提交且原问题仍有效时等待一次。超时、回执不明和部分送达均不自动重发。'],
        ['workflow_combinations','多来源研究与预约表格任务','关闭会停止相关任务和未投递的表格。保留原有网页查询与邮件转发设置。'],
        ['patrol_simulation','模拟本轮巡查','用已有规则和基线判断本轮变化。模型调用计入额度，预演不发通知。']
      ];
      const controls=data.controls;
      for(const [name,label,description] of options){
        panel.append(U.toggle(label,controls[name],async value=>{
          if(!value && name==='workflow_combinations'&&!confirm('关闭后，进行中的组合任务和未投递表格将失效。确认关闭？')){
            draw(panel,data,period,key);return;
          }
          const saved=await U.api('agent/quality-trends',{key:name,value,revision:controls.revision});
          controls[name]=value;controls.revision=saved.revision;
          if(panel.isConnected)draw(panel,data,period,key);
        },description));
      }
    }
  }

  async function render(root,token) {
    const panel = U.card('运行质量与版本对照','正在汇总最近的运行记录…');
    root.append(panel);
    try {
      const data = await U.api('agent/quality-trends');
      if (U.live(token) && panel.isConnected) draw(panel,data);
    } catch {
      if (U.live(token) && panel.isConnected) {
        panel.replaceChildren(U.node('h2','运行质量与版本对照'));
        note(panel,'暂时无法读取趋势，刷新页面后可重试。');
      }
    }
  }
  return {render};
})();
