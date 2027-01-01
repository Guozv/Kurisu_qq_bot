"use strict";
window.KurisuHybrid = (() => {
  const U = window.KurisuUI;
  const reasons = {
    queue_timeout:'排队超时', prepare_error:'请求准备失败', context_limit:'上下文超限', bad_request:'请求参数错误',
    stale:'内容过时', skipped:'已跳过', request_too_large:'请求过大',
    connect_failed:'连接失败', connect_timeout:'连接超时', first_timeout:'首段正文超时', generation_timeout:'正文生成超时',
    incomplete_stream:'流式响应提前结束', thinking_limit:'思考耗尽额度', bad_shape:'输出格式错误',
    candidate:'候选编号越界', unsafe_output:'输出含隐私信息', probe_failed:'合成测试未通过',
    input_limit:'输入超限', invalid_json:'解码失败', network:'网络异常', timeout:'超时', rate_limit:'接口繁忙', busy:'并发已满',
    server:'上游服务异常', invalid:'结果校验失败', auth:'密钥或权限异常', model:'未找到模型',
    unconfigured:'服务未配置', http:'接口错误', paused:'暂时停用', privacy:'脱敏未通过',
    foreground:'为前台请求留出资源', truncated:'回答被截断', empty:'没有返回正文',
  };
  const note = (parent, text) => parent.append(U.node('p', text, 'muted'));
  const latency = ms => ms == null ? '—' : ms + ' ms';

  function stats(parent, data) {
    const panel = U.node('details', undefined, 'hybrid-stats');
    panel.append(U.node('summary', '分流统计 · 北京时间 ' + data.date));
    const content = U.node('div');
    function draw(period) {
      const counts = data[period];
      content.replaceChildren(U.segments('统计范围', [['today','今日'],['total','累计']], period, draw));
      const metrics = U.node('dl', undefined, 'hybrid-metrics');
      const values = [
        ['本地请求', counts.attempts], ['成功', counts.success], ['失败', counts.failed],
        ['回退 GPT', counts.gpt], ['回退 DeepSeek', counts.deepseek], ['并发已满', counts.busy],
        ['平均耗时', latency(counts.avg_ms)], ['P95 约', latency(counts.p95_ms)],
        ['输入 / 输出 Token', counts.usage ? counts.input + ' / ' + counts.output : '未上报'],
      ];
      for (const [label,value] of values) {
        const item = U.node('div');
        item.append(U.node('dt', label), U.node('dd', String(value)));
        metrics.append(item);
      }
      content.append(metrics);
      const why = Object.entries(counts.reasons).map(([code,n]) => (reasons[code] || code) + ' ' + n);
      if (why.length) note(content, '未完成原因 · ' + why.join(' / '));
      note(content, '本地成功次数 / 分流任务数（含忙时直接回退）');
      for (const [task,label] of Object.entries(data.labels)) {
        const count = counts.tasks[task];
        const value = count ? count.success + ' / ' + count.total + ' · ' +
          Math.round(100 * count.success / count.total) + '%' : '暂无任务';
        const row = U.node('div', undefined, 'hybrid-share');
        row.append(U.node('span',label), U.node('strong',value));
        content.append(row);
      }
      note(content, '计数约每 15 秒保存。Token 仅统计接口返回的用量，测试请求不计入。');
    }
    draw('today');
    panel.append(content);
    parent.append(panel);
  }

  function render(root, data, gid) {
    if (!data) return;
    const info = data.runtime;
    const configured = info.available && info.configured;
    const now = Date.now() / 1000;
    const paused = Object.entries(info.paused_tasks||{}).filter(([,until])=>until>now);
    const blocked = info.blocked || (!info.paused_tasks && info.paused_until > now);
    const card = U.card(gid ? '辅助任务分流' : '混合模型 · Qwen',
      gid ? '聊天正文继续使用本群的 GPT 或 DeepSeek。混合模式只改变已启用功能的辅助模型。'
          : '仅作用于已选择混合模式的群。私聊、邮件、附件和工具调用沿用原有路径。');
    let state = !info.available ? '服务端未启用' : !configured ? '配置不完整' :
      !data.enabled ? '全局已关闭' : info.blocked ? reasons[info.blocked] :
      paused.length ? '部分任务暂停' : blocked ? '暂停至 ' + U.stamp(info.paused_until) :
      info.active ? '推理中' : info.last_error_at > info.last_success ? '上次请求失败' :
      info.last_success ? '最近连接正常' : '尚未测试';
    const head = U.node('div', undefined, 'hybrid-head');
    head.append(U.node('strong', info.model || '本地辅助模型'), U.badge(state,
      Boolean(configured && data.enabled && !blocked && info.last_success && info.last_success >= info.last_error_at),
      Boolean(blocked || !configured)));
    card.append(head);
    const notice = '默认将已授权的普通文字原文发送给第三方 Qwen，可能包含昵称、QQ 号和联系方式。凭据另行遮盖。脱敏仍可能漏识别。';
    note(card,notice);
    for (const [key, until] of paused) note(card, (data.labels?.[key]||key)+' 暂停至 '+U.stamp(until)+'，期间使用原模型。');
    if (configured && info.llama_mode) {
      const mode = {none:'已验证 reasoning_effort',template:'已验证模板参数',default:'使用接口默认参数'};
      note(card,'自动模式 · '+(mode[info.llama_mode]||'使用接口默认参数'));
    }

    if (gid) {
      const save = (changes, confirm) => U.job('ui.group.hybrid', {group:gid, changes},
        {label:'更新本群分流', confirm});
      card.append(U.segments('运行模式', [['original','原模式'], ['hybrid','混合模式']], data.mode,
        mode => mode === data.mode ? null : save({mode}, mode === 'hybrid' ?
          '允许本群按'+(data.redact_text?'脱敏':'原文')+'模式发送已选任务的文字？'+notice+' 请先取得群成员同意。' : ''),
        '切回原模式会保留任务开关。'));
      card.append(U.segments('本群 Qwen 文字', [['raw','原文'], ['redacted','脱敏']], data.redact_text?'redacted':'raw',
        mode => (mode==='redacted')===!!data.redact_text ? null :
          save({redact_text:mode==='redacted'},mode==='raw'?'将本群切换为原文？'+notice:''),
        '只影响本群已授权的辅助任务，不改变私人资料、群记忆和搬运授权。'));
      if (data.mode === 'hybrid') {
        if (!configured || !data.enabled || blocked) note(card,'暂时使用原模型。全局配置恢复后，以下已选任务会自动分流。');
        note(card,'正文中的个人信息可能无法全部识别。只在已获同意的群开启。记忆与画像任务可能处理历史发言。');
        for (const [task,label] of Object.entries(data.labels)) {
          card.append(U.toggle(label, data.tasks[task], value => save({[task]:value})));
        }
      }
      card.append(U.link('查看全局分流与连接状态','#global/models','control-link'));
    } else {
      note(card,'接口密钥' + (info.key_present ? '已配置' : '未配置') + ' · 运行状态最多延迟 15 秒');
      if (!info.available) note(card,'请在 qqbot 服务设置 HYBRID_ENABLED=true，并加载独立模型配置。');
      else {
        card.append(U.toggle('全局允许分流', data.enabled, enabled =>
          U.job('ui.hybrid.enabled', {enabled}, {label:enabled?'启用分流':'全部停用',
            confirm:enabled?'按各群设置恢复混合分流？'+notice:''}),
          '关闭后所有群立即恢复原模式，各群选择保留。'));
        note(card, '模型服务 · ' +
          (info.active ? '正在处理 ' + info.active + ' 个请求' : '空闲') +
          ' · 最近耗时 ' + latency(info.last_ms));
        note(card, '最近成功 ' + U.stamp(info.last_success) +
          (info.last_error ? ' · 最近异常 ' + U.stamp(info.last_error_at) + ' ' + reasons[info.last_error] : ''));
        const controls = U.node('div',undefined,'control-actions');
        for (const [kind,label] of [['models','测试连接'],['inference','测试推理']]) {
          controls.append(U.button(label, async () => {
            try { await U.job('ui.hybrid.check',{kind},{label,refresh:false}); }
            finally { if (location.hash === '#global/models') await U.reload(); }
          }, {disabled:!configured}));
        }
        controls.append(U.button('恢复分流', () => U.job('ui.hybrid.resume',{}, {label:'清除暂停状态'}),
          {disabled:!blocked || !configured}));
        controls.append(U.button('全部停用', () => U.job('ui.hybrid.enabled',{enabled:false},{label:'全部停用'}),
          {danger:true,disabled:!data.enabled}));
        card.append(controls);
        for (const task of ['judge','sticker','url']) {
          const label = data.labels[task];
          const until = info.paused_tasks?.[task];
          const recovering = info.recovering?.includes(task);
          const trial = info.half_open?.includes(task);
          const state = until > now ? '暂停至 '+U.stamp(until) :
            recovering ? '等待合成测试' : trial ? '等待单次试运行' : '正常';
          const support = info.constraints?.[task];
          const output = support == null ? '待检测' : support ? '已验证输出约束' : '本地校验';
          note(card, label+' · '+state+' · '+output);
          if (until > now || recovering || trial) {
            card.append(U.button('恢复'+label, () => U.job('ui.hybrid.resume',{kind:task},
              {label:'恢复'+label}), {disabled:!!info.blocked || !configured}));
          }
        }
        note(card,'测试连接仅检查模型列表。测试推理只发送固定测试文字，即使分流开关关闭也可手动测试。恢复分流仅清除暂停状态。');
      }
    }
    stats(card,data);
    root.append(card);
  }
  return {render};
})();
