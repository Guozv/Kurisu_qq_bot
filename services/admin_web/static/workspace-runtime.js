"use strict";
window.KurisuRuntime = (() => {
  const U = window.KurisuUI;
  const labels = {
    progress:'长时间处理时发送进度提醒', topics:'用直接引用补充记忆检索', freshness:'发送前检查讨论进展',
    recall:'按需回忆相关内容', relations:'学习群友互动习惯', feedback:'接受并使用反馈',
    quiet_memory:'提取低频群的长期记忆',
  };
  const reasons = {
    acquired:'已获得处理槽', queue_timeout:'排队超时', prepare_error:'请求准备失败', context_limit:'上下文超限',
    bad_request:'请求参数错误',
    connect_failed:'连接失败', connect_timeout:'连接超时', first_timeout:'首段正文超时', generation_timeout:'正文生成超时',
    incomplete_stream:'流式响应提前结束', thinking_limit:'思考耗尽额度', bad_shape:'输出格式错误',
    candidate:'候选编号越界', unsafe_output:'输出含隐私信息', probe_failed:'合成测试未通过',
    timeout:'超时', network:'网络异常', rate_limit:'接口限流', server:'服务端异常', busy:'并发已满',
    auth:'授权失败', model:'找不到模型', unconfigured:'服务未配置', http:'接口错误', request_too_large:'输入或上下文超限（HTTP 413）', paused:'暂时停用',
    privacy:'脱敏或预算校验失败', foreground:'为前台任务让出资源', truncated:'输出截断', length:'输出达到上限',
    empty:'空响应', invalid:'响应校验失败', failed:'失败', uncertain:'结果未确认', unknown:'结果未知',
    expired:'过期', fallback:'回退', cancelled:'取消', revoked:'权限变化', stale:'内容过时',
    skipped:'已跳过', disabled:'功能关闭', input_limit:'输入超限', invalid_json:'无效 JSON',
    invalid_response:'响应格式错误', provider_error:'模型服务错误', blocked:'已拦截',
    invalid_compaction_payload:'压缩结果无效', missing_compaction_fields:'缺少压缩字段',
    invalid_compaction_field_types:'压缩字段类型错误', invalid_ignorable_flag:'忽略标记无效',
    invalid_ltm_entry:'长期记忆格式错误', suspect_ltm_entry:'可疑记忆内容', empty_ltm_fields:'长期记忆字段为空',
    suspect_compaction_summary:'可疑摘要', contradictory_ignorable_payload:'忽略标记冲突',
    missing_human_evidence:'缺少群友发言证据', invalid_evidence_index:'证据编号越界或类型错误',
    ambiguous_quote:'摘录无法唯一定位', unmatched_quote:'原文与摘录不符',
    nonhuman_evidence:'引用机器人或空白发言',
    empty_compaction_summary:'摘要为空', contradiction:'原文与结论相反', value_mismatch:'时间、地点或数值不符',
    actor_mismatch:'人物归属不符', unsupported_joke:'玩笑不能作事实', duplicate_claim:'重复说法',
    no_support:'原文缺少依据', superseded:'已被新消息更正',
  };
  const percent = value => value == null ? '—' : value+'%';
  const timing = stats => stats.samples ? stats.p50+' / '+stats.p95+' ms' : '未上报';
  const usage = stats => stats.usage ? stats.input+' / '+stats.output : '未上报';

  function metrics(items) {
    const grid = U.node('dl', undefined, 'hybrid-metrics');
    for (const [name,value] of items) {
      const cell = U.node('div');
      cell.append(U.node('dt',name),U.node('dd',String(value)));
      grid.append(cell);
    }
    return grid;
  }

  function summary(node, stats, type) {
    node.append(metrics([
      [type === 'compression' ? '批次' : '任务',stats.events],
      [stats.attempts == null ? '成功 / 成功率' : '分流成功 / 全部任务占比',stats.success+' / '+percent(stats.success_rate)], ['耗时 P50 / P95',timing(stats.latency)],
      ['首包 P50 / P95',timing(stats.first)], ['输入 / 输出 Token',usage(stats)],
      ['截断 / 截断率',stats.truncated+' / '+percent(stats.truncation_rate)],['超时',stats.timeouts],['回退',stats.fallbacks],
    ]));
    if (stats.attempts != null) {
      node.append(metrics([
        ['实际调用 / 通过率',stats.attempts+' / '+percent(stats.accepted_rate)],
        ['排队 P50 / P95',timing(stats.queue)],['排队样本',stats.queue.samples],
        ['重试',stats.retries],['跳过',stats.skipped],
        ['请求超时率',percent(stats.timeout_rate)],
        ['格式错误 / 占比',stats.format_errors+' / '+percent(stats.format_rate)],
        ['含思考内容',stats.thinking],['回退率',percent(stats.fallback_rate)],
        ['回退成功 / 已记录',stats.fallback_success+' / '+stats.fallback_events+' · '+percent(stats.fallback_success_rate)],
        ['回退额外耗时 P50 / P95',timing(stats.fallback_latency)],
      ]));
      const errors = Object.entries(stats.fallback_reasons).map(([k,n]) => (reasons[k]||'其他原因')+' '+n);
      if (errors.length) node.append(U.node('p','回退异常 · '+errors.join(' / '),'muted'));
      for (const [label,counts] of [['跳过原因',stats.skip_reasons],['重试原因',stats.retry_reasons],['排队结果',stats.wait_outcomes]]) {
        const values = Object.entries(counts).map(([k,n]) => (reasons[k]||'其他原因')+' '+n);
        if (values.length) node.append(U.node('p',label+' · '+values.join(' / '),'muted'));
      }
    }
    if (stats.events) {
      node.append(U.node('p','耗时样本 '+stats.latency.samples+' · 首包样本 '+stats.first.samples+
        ' · 用量样本 '+stats.usage,'muted'));
      const failures = Object.entries(stats.reasons).map(([key,count]) => (reasons[key] || '其他原因')+' '+count);
      if (failures.length) node.append(U.node('p','原因 · '+failures.join(' / '),'muted'));
    }
  }

  function memoryPanel(result, retry, save) {
    const data = result.memory, main = result.stats.memory_call, local = result.stats.qwen_memory;
    const current = U.card('群记忆诊断','短期摘要和长期候选分别处理。单条候选失败不会撤销已保存的摘要。');
    const active = result.settings.values.memory_processing;
    if (result.group_id === '0' || result.scope === 'group') {
      const label = result.group_id === '0' ? '默认处理群记忆' : '处理本群记忆';
      const setting = U.toggle(label,active,value=>save({memory_processing:value}),
        '暂停后继续收集消息，已保存的记忆仍可用。到期照常清理，恢复不会延长保留时间。');
      if (result.settings.overrides.includes('memory_processing')) {
        setting.append(U.button(result.group_id==='0'?'恢复默认':'跟随全局',()=>save({memory_processing:null})));
      }
      current.append(setting);
    }
    current.append(metrics([
      ['待修复候选',data.pending],['两小时内到期',data.urgent],
      ['最长等待',data.oldest_seconds==null?'—':Math.floor(data.oldest_seconds/60)+' 分钟'],
      ['窗口外等待 P95（估算）',result.stats.memory_wait.latency.p95==null?'—':
        Math.round(result.stats.memory_wait.latency.p95/1000)+' 秒'],
    ]));
    if (data.pending && result.scope !== 'group') {
      current.append(U.node('p','切到单个群的运行分析可查看和提前重试。','muted'));
    }
    if (data.jobs.length) {
      const box = U.node('details');
      box.append(U.node('summary','待修复明细 · 优先显示最早过期的 '+data.jobs.length+' 条'),
        U.node('p','只显示原因和处理时间。手动与自动共用 '+data.max_attempts+' 次机会。','muted'));
      for (const job of data.jobs) {
        const row = U.row(reasons[job.reason]||'证据待核对',
          '已尝试 '+job.attempts+' 次 · '+U.stamp(job.expires)+' 到期');
        const ready = job.due <= result.end;
        if (!job.ticket) row.main.append(U.node('small','最后一次重试已领取','muted'));
        else if (ready) row.main.append(U.node('small','已排队','muted'));
        else {
          row.main.append(U.node('small','下次计划 '+U.stamp(job.due),'muted'));
          row.actions.append(U.button('提前重试',()=>retry(job.ticket),{disabled:!active}));
        }
        box.append(row.element);
      }
      current.append(box);
    }
    current.append(U.node('h3','近 '+result.days+' 个北京时间自然日'),metrics([
      ['短期批次成功率',percent(data.short_rate)],['长期首次入库 / 候选',data.accepted+' / '+data.proposed],
      ['首次入库率',percent(data.first_rate)],['本地纠正引用',data.realigned],
      ['模型重试次数',data.repair_attempts],['已恢复候选',data.recovered],
      ['已结束候选的恢复率',percent(data.recovery_rate)],['核验后排除',data.discarded||0],['耗尽 / 到期',data.exhausted+' / '+data.expired],
      ['缺少有效主题',data.unrepairable],['跳过纯占位消息',data.placeholder_messages],
    ]));
    const issues = Object.entries(data.reasons).map(([reason,n])=>(reasons[reason]||'其他')+' '+n);
    if (issues.length) current.append(U.node('p','候选校验失败次数 · '+issues.join(' / '),'muted'));
    current.append(U.node('h3','近 '+result.days*24+' 小时模型用量'),metrics([
      ['原模型调用',main.events],['输入 / 输出 Token',usage(main)],
      ['Qwen 尝试',local.attempts],['Qwen 输入 / 输出 Token',usage(local)],
    ]),U.node('p','用量仅统计接口上报的样本。窗口外等待按已处理批次中最早滑出窗口的消息估算。','muted'));
    return current;
  }

  function report(result, retry, save) {
    const {stats,delivery,backlog,auto,index,feedback} = result;
    const output = U.node('section');
    const current = U.card('当前积压','每群最近 '+backlog.window+' 条保留在近期窗口。待压缩仅统计窗口外消息。重试另含低频群提取任务。');
    current.append(metrics([
      ['待压缩消息',backlog.pending],['待重试批次',backlog.retry_batches],['待重试消息',backlog.retry_rows],
      ['两小时内过期',backlog.urgent],['最长等待',backlog.oldest_seconds == null ? '—' :
        Math.floor(backlog.oldest_seconds/60)+' 分钟'],['待学习画像消息',backlog.profiles],
    ]));
    const chat = U.card('聊天回复','进度提醒已确认 '+stats.progress.success+' 次。');
    summary(chat,stats.chat,'chat');
    const sent = U.node('details');
    sent.append(U.node('summary','查看近期交付指标'), U.node('p',
      '仅统计仍保留耗时记录的投递，最多回看 7 天。与上方回复样本可能重叠，不合并计数。','muted'),
      metrics([['交付记录',delivery.events],['已确认',delivery.success],['自动接话',delivery.auto],
        ['生成耗时 P50 / P95',timing(delivery.latency)],['排队 P50 / P95',timing(delivery.queue)],
        ['已记录的记忆检索',delivery.searches]]));
    chat.append(sent);
    const memory = U.card('记忆压缩','共处理 '+stats.compression.units+' 条次，包含重试。成功批次中有 '+
      stats.compression.ignored+' 批被判定为闲聊。低频群提取成功 '+stats.compression.quiet_saved+' 批。已过期 '+result.expired+' 条。');
    summary(memory,stats.compression,'compression');
    const life = result.lifecycle;
    if (life) {
      memory.append(U.node('h3','压缩重试与消息去向'),metrics([
        ['重试恢复 / 尝试',life.recovered+' / '+life.retries],['重试恢复率',percent(life.recovery_rate)],
        ['尚未处理的群友消息',backlog.unprocessed],['其中两小时内到期',backlog.urgent_unprocessed],
        ['未处理就过期',life.expired_unprocessed],['已提取后过期',life.extracted],
        ['重试耗尽',life.exhausted],['超容量移除',life.capacity],
      ]), U.node('p','尚未处理数含最近消息窗口。已完成提取、耗尽重试和机器人发言均不计入未处理过期。'+
        (life.legacy_expired ? '旧版另有 '+life.legacy_expired+' 条过期记录，无法区分原因。':''),'muted'));
    }
    const routed = U.card('Qwen 辅助模型分流','默认 8K 上下文、单槽，配置值不超过服务实际上限。接话默认 10 秒超时回退，表情默认 20 秒超时跳过，链接概括默认 15 秒。');
    routed.append(U.node('p','整体完成率按符合分流条件的任务计算，实际调用含重试。接话 SKIP 和表情 0 均算完成。回退按未完成且未标记跳过的任务估算。','muted'));
    const live = result.qwen_live;
    if (live) {
      const relay = live.relay || {}, waiting = live.waiting && Object.entries(live.waiting)
        .filter(([,n]) => n).map(([k,n]) => live.labels[k]+' '+n);
      routed.append(U.node('p','全局槽位快照 · 状态可能延迟 15 秒。','muted'),metrics([
        ['当前占用任务',live.active_tasks ? live.active_tasks.map(k=>live.labels[k]).join('、')||'空闲':'未上报'],
        ['等待中',waiting ? waiting.join('、')||'无':'未上报'],['服务上下文上限',live.context_tokens ?? '未上报'],
        ['前台有效上限',live.effective_context ?? '未上报'],
      ]));
      if (live.relay !== undefined) routed.append(metrics([
        ['搬运待预检',relay.prescreen_pending ?? '未上报'],['搬运等待中',relay.prescreen_waiting ?? '未上报'],
        ['搬运最长等待',relay.prescreen_pending && relay.prescreen_oldest_seconds!=null ? relay.prescreen_oldest_seconds+' 秒':'—'],
        ['搬运媒体失败',relay.prescreen_media_failed ?? '未上报'],['搬运模型失败',relay.prescreen_model_failed ?? '未上报'],
        ['单图超限 · 停止重试',relay.prescreen_oversized ?? '未上报'],
      ]));
    }
    routed.append(U.node('h3','前台群聊任务'));
    summary(routed,stats.qwen,'qwen');
    routed.append(U.node('h3','后台群聊任务'));
    summary(routed,stats.qwen_background,'qwen_background');
    for (const [key,name] of Object.entries(result.tasks)) {
      const item = stats[key];
      const section = U.node('details');
      section.append(U.node('summary',name+' · 整体完成率 '+percent(item.success_rate)+'（'+item.success+'/'+item.events+'） · 调用通过率 '+percent(item.accepted_rate)));
      summary(section,item,key);
      routed.append(section);
    }
    const activity = U.card('主动接话与自动配图',
      '配图率按已记录的配图任务计算。审核拦截按候选图片的落选次数计，同一张图可能多次被拦截。');
    activity.append(metrics([
      ['判断次数',auto.judged],['通过判断',auto.judge_pass],['实际接话',auto.sent],
      ['补充后重答',auto.retry],['过时取消',auto.cancel],['配图任务',stats.sticker.events],
      ['已配图 / 配图率',stats.sticker.success+' / '+percent(stats.sticker.success_rate)],
      ['配图等待 P50 / P95',timing(stats.sticker.latency)],['审核拦截',result.sticker_blocked],
    ]));
    memory.append(U.node('h3','记忆召回与当前索引'),metrics([
      ['召回尝试',stats.recall.events],['命中 / 命中率',stats.recall.success+' / '+percent(stats.recall.success_rate)],
      ['检索 P50 / P95',timing(stats.recall.latency)],['已索引 / 当前有效记忆',index.indexed+' / '+index.active],
      ['索引覆盖率',percent(index.coverage)],
    ]));
    const opinions = U.card('用户反馈','待审核为当前未处理的建议，其他数字按反馈提交时间统计。');
    opinions.append(metrics([
      ['当前待审核',feedback.pending],['正向反馈',feedback.positive],['负向反馈与纠正',feedback.negative],
      ['不应接话',feedback.restrained],['图片误选',feedback.not_sticker],
      ['旧显卡信息',feedback.gpu],['称呼纠正',feedback.no_name],
    ]));
    output.append(current);
    if (result.memory) output.append(memoryPanel(result, retry, save));
    output.append(chat,routed,activity,memory,opinions);
    return output;
  }

  function numeric(name, key, config, save) {
    const [lo,hi] = config.ranges[key];
    const section = U.node('div',undefined,'setting-row');
    const controls = U.node('div',undefined,'control-actions');
    const input = U.node('input',undefined,'workspace-input');
    input.type = 'number';
    input.min = lo;
    input.max = hi;
    input.step = '1';
    input.value = config.values[key];
    input.required = true;
    input.setAttribute('aria-label',name);
    const step = delta => { input.value = Math.max(lo, Math.min(hi, Number(input.value)+delta)); };
    const amount = key.endsWith('_input') ? 100 : key.endsWith('_output') ? 8 : 1;
    controls.append(U.button('− '+amount,()=>step(-amount)),U.button('+ '+amount,()=>step(amount)),
      U.button('应用',()=>{
        if (input.reportValidity()) return save({[key]:Number(input.value)});
      }));
    section.append(U.node('strong',name+'（'+lo+' 至 '+hi+'）'),input,controls);
    return section;
  }

  function controls(config, gid, save, opened) {
    const area = U.node('section');
    const intro = U.card(gid?'本群设置':'全局默认设置',gid
      ? '这里只修改当前群。未单独设置的项目跟随全局，切换统计范围不会改变设置目标。'
      : '对未单独设置的群生效。私聊延迟仅影响进度提醒，统计中不包含私聊。');
    const title = (label,key) => label+(gid && !config.overrides.includes(key)?' · 跟随全局':'');
    const reset = key => {
      if (config.overrides.includes(key)) {
        const row = U.node('div',undefined,'control-actions');
        row.append(U.button(gid?'跟随全局':'恢复默认',()=>save({[key]:null})));
        return row;
      }
      return '';
    };
    for (const [key,label] of Object.entries(labels)) {
      const row = U.toggle(label, config.values[key], enabled=>save({[key]:enabled}),
        gid && !config.overrides.includes(key)?'跟随全局':'');
      row.append(reset(key));
      intro.append(row);
    }
    const delay = U.card('进度提醒延迟');
    for (const [key,label] of [['group_delay','群聊等待秒数'],['private_delay','私聊等待秒数']]) {
      if (key in config.values) delay.append(numeric(title(label,key),key,config,save),reset(key));
    }
    const aux = U.card('辅助模型参数','仅调整已启用分流的任务。实际耗时还受当前业务剩余时间限制。');
    aux.append(U.segments(title('上下文窗口','context'),config.contexts.map(x=>[x,String(x)]),
      config.values.context,context=>save({context})),reset('context'));
    const modes = {auto:'自动探测',none:'关闭推理',template:'模板关闭思考',stream:'仅流式',default:'服务端默认'};
    aux.append(U.segments(title('推理与流式输出','thinking'),config.thinking.map(k=>[k,modes[k]]),
      config.values.thinking,thinking=>save({thinking})),reset('thinking'));
    for (const [task,label] of [['judge','接话判断'],['sticker','表情选择'],['url','链接概括']]) {
      const panel = U.node('details');
      panel.open = opened.has(task);
      panel.ontoggle = () => {
        if (panel.isConnected) {
          if (panel.open) opened.add(task);
          else opened.delete(task);
        }
      };
      panel.append(U.node('summary',label+' · '+config.values[task+'_seconds']+' 秒'));
      for (const [suffix,name] of [['seconds','超时秒数'],['input','输入 Token 上限'],['output','输出 Token 上限']]) {
        const key = task+'_'+suffix;
        panel.append(numeric(title(label+name,key),key,config,save),reset(key));
      }
      aux.append(panel);
    }
    area.append(intro,delay,aux);
    return area;
  }

  function featureUsage(root, token) {
    const panel = U.card('功能使用统计',
      '全局汇总，按北京时间自然日统计，含今天。每 15 秒合并一次。插件、工具和管理操作分别计数，同一请求可调用多个功能。');
    const controls = U.node('div'), results = U.node('div');
    const labels = {plugin:'QQ 插件',tool:'Agent 工具',admin:'管理操作'};
    let generation = 0, days = 7;
    panel.append(controls, results);
    root.append(panel);

    async function load(next) {
      const seq = ++generation;
      days = next;
      controls.replaceChildren(U.segments('功能统计时段',[[7,'近 7 天'],[30,'近 30 天']],days,load),
        U.button('刷新使用统计',()=>load(days)));
      try {
        const data = await U.api('runtime/usage?days='+days);
        if (!U.live(token) || seq !== generation) return;
        results.replaceChildren(U.node('p',data.start+' 至 '+data.end+' · 按调用次数排序','muted'));
        if (!data.items.length) {
          results.append(U.node('p','所选时段暂无功能调用记录。'));
          return;
        }
        const totals = ['calls','successes','failures','elapsed_ms'].map(
          key=>data.items.reduce((sum,item)=>sum+item[key],0));
        const average = (ms,n) => (ms/n).toFixed(1)+' ms';
        results.append(metrics([['调用次数',totals[0]],['成功',totals[1]],['失败',totals[2]],
          ['平均耗时',average(totals[3],totals[0])]]));
        const more = U.node('details');
        more.append(U.node('summary','查看其余 '+(data.items.length-5)+' 项功能'));
        data.items.forEach((item,index)=>{
          const title = item.label ? item.label+'（'+item.name+'）' : item.name;
          const row = U.row(labels[item.kind]+' · '+title,
            '调用 '+item.calls+' 次 · 成功 '+item.successes+' · 失败 '+item.failures+
            ' · 平均耗时 '+average(item.elapsed_ms,item.calls)+' · 总耗时 '+item.elapsed_ms+' ms');
          (index < 5 ? results : more).append(row.element);
        });
        if (data.items.length > 5) results.append(more);
      } catch {
        if (U.live(token) && seq === generation) results.replaceChildren(U.node('p','暂时无法读取功能统计，请刷新重试。'));
      }
    }
    void load(days);
  }

  async function render(root, data, route, token) {
    const gid = route.group || '';
    const path = gid?'groups/'+gid+'/runtime':'runtime';
    const filters = U.card('群聊运行分析','只统计当前已授权群的汇总指标。选择最近一段时间查看，积压始终显示当前值。');
    const range = U.node('div'), message = U.node('p','','muted'), analysis = U.node('div'), config = U.node('div');
    const opened = new Set();
    let days = 1, scope = gid?'group':'all', generation = 0;
    filters.append(range,message,U.button('刷新统计',()=>load()));
    if (!gid) featureUsage(root, token);
    root.append(filters,analysis,config);

    function showSettings(settings) {
      config.replaceChildren(controls(settings,gid,save,opened));
    }
    async function save(changes) {
      const response = await U.api(path,{changes});
      if (!U.live(token)) return;
      if ('memory_processing' in changes) await load();
      else showSettings(response);
      U.notice(gid?'本群设置已更新。':'全局默认设置已更新。');
    }
    async function load() {
      const seq = ++generation;
      const result = await U.api(path+'?days='+days+(gid?'&scope='+scope:''));
      if (!U.live(token) || seq !== generation || result.group_id !== (gid || '0')) return;
      range.replaceChildren(U.segments('统计时段',[[1,'1 天'],[7,'7 天'],[30,'30 天']],days,
        next=>{days=next;return load();}));
      if (gid) range.append(U.segments('统计范围',[['group','本群'],['all','全部授权群']],scope,
        next=>{scope=next;return load();}));
      message.textContent = '最近 '+days+' 天 · '+result.groups+' 个群 · 北京时间 '+U.stamp(result.start)+' 至 '+U.stamp(result.end)+'。首包时间和用量仅统计服务实际上报的样本。';
      analysis.replaceChildren(report(result,async ticket=>{
        await U.api(path+'/memory-retry',{ticket});
        if (!U.live(token)) return;
        U.notice('已提前排队，等待后台处理。');
        await load();
      },save));
      showSettings(result.settings);
    }
    await load();
  }
  return {render};
})();
