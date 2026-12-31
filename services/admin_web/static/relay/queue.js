import {
  actions, api, badge, box, button, card, confirmAction, dangerous, empty, groupLabel,
  groupName, head, live, models, node, note, primary, queueLabels, reviewLabels, select, stamp, U
} from './shared.js';

const errorLabels = {
  bad_request: '请求参数错误（HTTP 400）',
  request_too_large: '请求超限（HTTP 413）',
  invalid_fields: '返回字段、ID 或结构错误',
  invalid_json: 'JSON 解析失败',
  connect_failed: '连接失败',
  truncated: '模型输出截断',
  generation_timeout: '生成超时',
};
const workerStates = {
  working: '工作中', idle: '空闲', paused: '已暂停', offline: '离线', waiting_quota: '等待额度'
};
const stageLabels = {
  intake: '入库初评', context: '上下文补充', outbound: '出库复评', delivery: '投递发送'
};
const tierLabels = {
  0: 'P0 人工优先', 1: 'P1 实时素材', 2: 'P2 自动重试', 3: 'P3 历史素材'
};
const retryableStatuses = [
  'model_unavailable', 'waiting_quota', 'waiting_intake_quota', 'waiting_outbound_quota',
  'waiting_vision', 'missing_context'
];
const waitingStatuses = [
  'pending_intake', 'pending_context', 'pending_outbound', 'pending_delivery',
  'waiting_quota', 'waiting_intake_quota', 'waiting_outbound_quota', 'waiting_delivery_quota',
  'waiting_vision'
];
const filterStatusOptions = [
  'pending_intake', 'pending_context', 'pending_outbound', 'pending_delivery', 'in_outbox',
  'sending', 'waiting_quota', 'waiting_intake_quota', 'waiting_outbound_quota',
  'waiting_delivery_quota', 'waiting_vision', 'model_unavailable', 'delivery_failed',
  'delivery_uncertain', 'missing_context', 'intake_done', 'outbound_done', 'sent', 'cancelled',
  'paused', 'review_only', 'review_pending', 'skipped', 'excluded', 'revoked', 'archived'
];
const labelFor = st => st === 'paused' ? '已暂停' : (queueLabels[st] || st);
function formatRate(val) {
  const n = Number(val);
  if (!Number.isFinite(n) || n <= 0) return '0';
  return n < 10 ? n.toFixed(1).replace(/\.0$/, '') : String(Math.round(n));
}
function formatPct(val) {
  const n = Number(val);
  if (!Number.isFinite(n) || n <= 0) return '0%';
  return (Math.round(n * 10) / 10).toString() + '%';
}
function formatDuration(seconds) {
  const n = Number(seconds);
  if (!Number.isFinite(n) || n <= 0) return '0 秒';
  if (n < 60) return (n < 10 ? n.toFixed(1).replace(/\.0$/, '') : Math.round(n)) + ' 秒';
  const mins = Math.floor(n / 60);
  const secs = Math.round(n % 60);
  return secs ? mins + ' 分 ' + secs + ' 秒' : mins + ' 分钟';
}
function formatEta(seconds) {
  if (seconds == null) return '暂无法估算';
  const n = Number(seconds);
  if (!Number.isFinite(n) || n < 0) return '暂无法估算';
  if (n < 60) return '约 1 分钟内';
  if (n < 3600) return '约 ' + Math.max(1, Math.round(n / 60)) + ' 分钟';
  return '约 ' + (n / 3600).toFixed(1).replace(/\.0$/, '') + ' 小时';
}
function formatMs(ms) {
  const n = Number(ms);
  if (!Number.isFinite(n) || n <= 0) return '0 ms';
  if (n >= 1000) return (n / 1000).toFixed(1).replace(/\.0$/, '') + ' s';
  return Math.round(n) + ' ms';
}
function workerStateBadge(state) {
  const key = Object.hasOwn(workerStates, state) ? state : 'idle';
  const el = node('span', workerStates[key], 'status-tag relay-worker-state is-' + key);
  return el;
}
function tierBadge(tier) {
  if (tier === null || tier === undefined || tier === '') return node('span', '—', 'relay-note');
  const raw = String(tier).trim().toUpperCase();
  const label = /^[0-3]$/.test(raw) ? 'P' + raw : raw;
  const cls = /^P[0-3]$/.test(label) ? ' is-' + label.toLowerCase() : '';
  return node('span', label, 'relay-tier' + cls);
}
function statCell(label, value) {
  return box('relay-worker-stat', node('span', label, 'relay-note'), node('strong', String(value)));
}

function queuePanel(data) {
  const qInitial = data.queue || {counts:{},items:[]};
  const root = box('relay-stack relay-queue-panel');
  const alertsBox = box('relay-alerts');
  const workersBox = box('relay-workers');
  const controlsCard = card('');
  controlsCard.classList.add('relay-stack');
  const metricsCard = card('');
  metricsCard.classList.add('relay-stack');
  const sourceCard = card('');
  sourceCard.classList.add('relay-stack');
  const summaryCard = card('');
  summaryCard.classList.add('relay-stack');
  const listCard = card('');
  listCard.classList.add('relay-stack');
  const listStatus = note('');
  listStatus.setAttribute('role', 'status');
  const taskList = box('');

  const queueControl = (op, id, d) => data.act('queue_control', id ? {op, id} : {op}, d);
  const scrollToTasks = () => listCard.scrollIntoView({behavior:'smooth', block:'start'});

  const gidSet = new Map();
  for (const s of (data.sources || [])) gidSet.set(s.gid, groupLabel(data, s.gid));
  for (const row of (qInitial.by_source || [])) {
    if (row.gid && !gidSet.has(row.gid)) gidSet.set(row.gid, groupLabel(data, row.gid));
  }
  for (const j of (qInitial.items || [])) {
    if (j.gid && !gidSet.has(j.gid)) gidSet.set(j.gid, groupLabel(data, j.gid));
  }

  const filterRow = box('relay-queue-filters');
  const gidSel = select(filterRow, '来源群', 'gid', [['', '全部来源'], ...gidSet.entries()]);
  const statusSel = select(filterRow, '任务状态', 'status', [
    ['', '全部状态'],
    ...filterStatusOptions.map(st => [st, labelFor(st)])
  ]);
  const tierSel = select(filterRow, '优先级', 'tier', [
    ['', '全部优先级'],
    ...Object.entries(tierLabels).map(([k, v]) => [k, v])
  ]);

  let seq = 0;
  async function loadQueue(force = false) {
    const request = ++seq;
    const params = new URLSearchParams({limit: '60'});
    if (gidSel.value) params.set('gid', gidSel.value);
    if (statusSel.value) params.set('status', statusSel.value);
    if (tierSel.value) params.set('tier', tierSel.value);
    const next = await api('relay/queue?' + params);
    if (!live(data.token) || request !== seq) return;
    if (!force && (data.pending || document.querySelector('dialog[open]'))) return;
    data.queue = next;
    renderDynamic(next);
  }

  const applyBtn = button('筛选', () => loadQueue(true), primary);
  const resetBtn = button('重置', () => {
    gidSel.value = '';
    statusSel.value = '';
    tierSel.value = '';
    return loadQueue(true);
  });
  filterRow.append(applyBtn, resetBtn);
  const onFilterChange = () => loadQueue(true).catch(e => {
    if (live(data.token)) U.notice(e.message, true);
  });
  gidSel.onchange = statusSel.onchange = tierSel.onchange = onFilterChange;

  function syncSourceOptions(q) {
    let added = false;
    for (const row of (q.by_source || [])) {
      if (row.gid && !gidSet.has(row.gid)) {
        const text = groupLabel(data, row.gid);
        gidSet.set(row.gid, text);
        const opt = node('option', text);
        opt.value = row.gid;
        gidSel.append(opt);
        added = true;
      }
    }
    for (const j of (q.items || [])) {
      if (j.gid && !gidSet.has(j.gid)) {
        const text = groupLabel(data, j.gid);
        gidSet.set(j.gid, text);
        const opt = node('option', text);
        opt.value = j.gid;
        gidSel.append(opt);
        added = true;
      }
    }
    return added;
  }

  function renderDynamic(q) {
    syncSourceOptions(q);
    const v2 = data.v2 || {};
    const workers = q.workers || {};
    const intake = workers.intake || {};
    const outbound = workers.outbound || {};
    const metrics = q.metrics || {};
    const alerts = q.alerts || [];
    const health = q.qwen || {};
    const now = Date.now() / 1000;
    const intakePaused = !!(intake.paused ?? v2.intake_paused);
    const outboundPaused = !!(outbound.paused ?? v2.outbound_paused);
    const historyPaused = !!(workers.history_paused ?? v2.history_paused);

    // 1. Alert banners
    alertsBox.replaceChildren();
    alertsBox.hidden = !alerts.length;
    for (const al of alerts) {
      const isErr = al.level === 'error';
      const banner = box('relay-alert ' + (isErr ? 'is-error' : 'is-warn'));
      banner.setAttribute('role', isErr ? 'alert' : 'status');
      banner.append(
        node('span', isErr ? '严重' : '提醒', 'relay-alert-tag'),
        node('span', al.message || al.code || '队列异常')
      );
      if (al.code) banner.append(node('span', al.code, 'relay-alert-code'));
      alertsBox.append(banner);
    }

    // 2. Worker cards
    const intakeName = (models[intake.model] || intake.model || 'Qwen') + ' · 入库评分';
    const intakeCard = card('');
    intakeCard.classList.add('relay-worker-card');
    const intakeStats = box('relay-worker-stats',
      statCell('当前批次', (intake.current_batch_items ?? 0) + ' 件素材 / ' + (intake.current_batch_images ?? 0) + ' 张预览图'),
      statCell('已耗时', formatDuration(intake.elapsed_seconds)),
      statCell('等待分布', '实时 ' + (intake.live_waiting ?? 0) + ' / 重试 ' + (intake.retry_waiting ?? 0) + ' / 历史 ' + (intake.history_waiting ?? 0)),
      statCell('处理速度', formatRate(intake.rate_per_min) + ' 件/分钟'),
      statCell('预计耗时', formatEta(intake.eta_seconds))
    );
    intakeCard.append(head(intakeName, workerStateBadge(intakePaused ? 'paused' : (intake.state || 'idle'))), intakeStats);
    if (intake.offline_since) intakeCard.append(note('离线始于 ' + stamp(intake.offline_since)));
    if (intake.last_error) intakeCard.append(node('p', '最近错误：' + intake.last_error, 'relay-warning'));
    intakeCard.append(actions(
      button(intakePaused ? '恢复初评' : '暂停初评', () => queueControl(intakePaused ? 'resume_intake' : 'pause_intake'), intakePaused ? primary : {}),
      button('重新探测', () => queueControl('probe_models')),
      button('查看任务', scrollToTasks)
    ));

    const outName = (models[outbound.model] || outbound.model || 'GPT') + ' · 出库复评';
    const outCard = card('');
    outCard.classList.add('relay-worker-card');
    const outStats = box('relay-worker-stats',
      statCell('等待复评', (outbound.waiting ?? 0) + ' 条'),
      statCell('小时额度', (outbound.hourly_used ?? 0) + ' / ' + (outbound.hourly_limit ?? 6)),
      statCell('今日额度', (outbound.daily_used ?? 0) + ' / ' + (outbound.daily_limit ?? 30)),
      statCell('平均耗时', formatDuration(outbound.avg_seconds))
    );
    if (outbound.recover_at) outStats.append(statCell('额度恢复', stamp(outbound.recover_at)));
    outCard.append(head(outName, workerStateBadge(outboundPaused ? 'paused' : (outbound.state || 'idle'))), outStats);
    if (outbound.last_error) outCard.append(node('p', '最近错误：' + outbound.last_error, 'relay-warning'));
    outCard.append(actions(
      button(outboundPaused ? '恢复复评' : '暂停复评', () => queueControl(outboundPaused ? 'resume_outbound' : 'pause_outbound'), outboundPaused ? primary : {}),
      button('查看任务', scrollToTasks)
    ));

    workersBox.replaceChildren(intakeCard, outCard);

    // 3. Global controls
    controlsCard.replaceChildren(
      head('全局队列控制', badge(historyPaused ? '历史补拉已暂停' : '历史补拉运行中', !historyPaused)),
      actions(
        button(historyPaused ? '恢复历史' : '暂停历史', () => queueControl(historyPaused ? 'resume_history' : 'pause_history'), historyPaused ? primary : {}),
        button('立即重试失败任务', () => queueControl('retry_failed')),
        button('清理冗余历史任务', () => confirmAction(
          '清理冗余历史任务',
          '此操作仅移除自动迁移产生的、针对已评分素材的冗余排队初评任务；不会删除任何素材，也不会删除或覆盖已有评分。确认继续？',
          '确认清理',
          d => queueControl('clean_redundant_history', undefined, d),
          dangerous
        ), dangerous)
      )
    );
    if (health.since) {
      controlsCard.append(node('p', 'Qwen 从 ' + stamp(health.since) + ' 起离线，初评、复评共用退避时间。'
        + (health.until > now ? '下次尝试 ' + stamp(health.until) : '等待可用任务验证恢复。')
        + (health.error ? ' 最近错误 ' + health.error : ''), 'relay-warning'));
    } else if (health.recovered_at) {
      controlsCard.append(note('Qwen 已于 ' + stamp(health.recovered_at) + ' 恢复连接。'));
    }

    // 4. Performance metrics summary
    const mGrid = box('relay-funnel relay-queue-metrics');
    for (const [label, val] of [
      ['新增/分钟', formatRate(metrics.new_items_per_min)],
      ['初评/分钟', formatRate(metrics.intake_per_min)],
      ['复评/分钟', formatRate(metrics.outbound_per_min)],
      ['平均批耗时', formatMs(metrics.avg_batch_ms)],
      ['P50 / P95', formatMs(metrics.p50_ms) + ' / ' + formatMs(metrics.p95_ms)],
      ['最长实时等待', formatDuration(metrics.oldest_live_wait_seconds)],
      ['超时率', formatPct(metrics.timeout_rate)],
      ['JSON 解析失败率', formatPct(metrics.invalid_json_rate)],
      ['缓存命中率', formatPct(metrics.cache_hit_rate)],
      ['今日请求', String(metrics.daily_requests ?? 0)]
    ]) {
      mGrid.append(box('relay-funnel-cell', node('span', label, 'relay-note'), node('strong', val)));
    }
    const mExtra = [];
    if (metrics.current_batch_size != null && metrics.current_batch_size > 0) mExtra.push('当前批大小 ' + metrics.current_batch_size);
    if (metrics.recent_failure_rate != null && metrics.recent_failure_rate > 0) mExtra.push('近期失败率 ' + formatPct(metrics.recent_failure_rate));
    if (metrics.eta_seconds != null) mExtra.push('队列预计清空 ' + formatEta(metrics.eta_seconds));
    metricsCard.replaceChildren(
      head('性能指标', mExtra.length ? note(mExtra.join(' · ')) : note('每 5 秒自动刷新')),
      mGrid
    );

    // 5. Source-group queue table
    const bySource = q.by_source || [];
    sourceCard.replaceChildren(head('来源群队列分布', note('横向滚动可查看全部列')));
    if (bySource.length) {
      const wrap = box('relay-table-wrap');
      const table = node('table', undefined, 'relay-table');
      const thead = node('thead');
      const hrow = node('tr');
      for (const col of ['来源群', '新素材', '等待初评', '等待复评', '等待发送', '失败']) {
        const th = node('th', col);
        th.scope = 'col';
        hrow.append(th);
      }
      thead.append(hrow);
      const tbody = node('tbody');
      for (const row of bySource) {
        const tr = node('tr');
        const nameCell = node('td');
        nameCell.append(node('strong', groupName(data, row.gid)));
        const split = [];
        if (row.live_waiting) split.push('实时 ' + row.live_waiting);
        if (row.retry_waiting) split.push('重试 ' + row.retry_waiting);
        if (row.history_waiting) split.push('历史 ' + row.history_waiting);
        if (split.length) nameCell.append(node('div', split.join(' · '), 'relay-note'));
        tr.append(nameCell);
        for (const key of ['new_items', 'pending_intake', 'pending_outbound', 'pending_delivery', 'failed']) {
          const val = Number(row[key] ?? 0);
          const td = node('td', String(val), key === 'failed' && val > 0 ? 'relay-num is-danger' : 'relay-num');
          tr.append(td);
        }
        tbody.append(tr);
      }
      table.append(thead, tbody);
      wrap.append(table);
      sourceCard.append(wrap);
    } else {
      empty(sourceCard, '暂无来源群队列统计。');
    }

    // 6. Status counts chips
    const chips = box('relay-actions');
    for (const [st, cnt] of Object.entries(q.counts || {})) {
      chips.append(badge(labelFor(st) + ' ' + cnt, st === 'sent', ['model_unavailable', 'delivery_failed', 'delivery_uncertain', 'missing_context'].includes(st)));
    }
    summaryCard.replaceChildren(
      head('持久化处理队列', note('自动刷新间隔 5 秒')),
      note('Qwen 忙碌或断线不计失败，单件失败后依次等 1、5、15、30、60 分钟，之后每小时重试。过期初评仅供审阅，素材最多保留 72 小时。'),
      note('人工任务优先。每处理 3 批新素材，会安排 1 批到期重试。恢复积压时，同一目标群至少间隔 120 秒。'),
      chips
    );

    // 7. Task list
    const items = q.items || [];
    const activeFilters = [
      gidSel.value ? groupName(data, gidSel.value) : '',
      statusSel.value ? labelFor(statusSel.value) : '',
      tierSel.value || ''
    ].filter(Boolean);
    listStatus.textContent = '当前显示 ' + items.length + ' 条任务' + (activeFilters.length ? '（筛选：' + activeFilters.join(' · ') + '）' : '');
    taskList.replaceChildren();
    for (const j of items) {
      const paused = !!j.paused;
      const isScoring = ['intake','context','outbound'].includes(j.stage)
        && (['pending_intake','pending_context','pending_outbound','model_unavailable','waiting_vision',
             'waiting_quota','waiting_intake_quota','waiting_outbound_quota'].includes(j.status));
      const waiting = waitingStatuses.includes(j.status) || j.retry_scheduled;
      const running = Number(j.lease_until) > now;
      const state = j.review_status || (j.status==='review_pending'?'pending':j.status==='skipped'?'skipped':'');
      const titleRow = actions(
        tierBadge(j.priority_tier),
        badge(state && j.status==='category_mismatch' ? reviewLabels[state] : paused ? '已暂停' : (j.retry_scheduled ? 'Qwen 自动重试' : labelFor(j.status)), j.status === 'sent', ['model_unavailable', 'delivery_failed', 'delivery_uncertain', 'missing_context'].includes(j.status)),
        node('strong', j.review_reason || j.skip_reason || (running ? '处理中' : ''))
      );
      if (j.display_category) titleRow.append(badge(j.display_category));
      if (state && !['category_mismatch','skipped','review_pending'].includes(j.status)) titleRow.append(badge(reviewLabels[state],false,state==='pending'));
      if (j.manual_boost) titleRow.append(badge('置顶', true));
      if (j.last_error_code && isScoring) titleRow.append(badge(errorLabels[j.last_error_code] || j.last_error_code, false, true));
      if (j.excluded) titleRow.append(badge('已排除', false, true));
      if (waiting && j.review_only) titleRow.append(badge('仅供审阅'));
      if (waiting && !j.review_only && j.near_deadline) titleRow.append(badge('1 小时内截止', false, true));

      const infoParts = [
        stageLabels[j.stage] || j.stage,
        j.model ? (models[j.model] || j.model) : '',
        groupName(data, j.gid),
        j.source_kind || '',
        ['intake','outbound'].includes(j.stage) ? '失败 ' + (j.attempts ?? 0) + ' 次' : '',
        j.batch_limit && isScoring ? '拆批后每批 ' + j.batch_limit + ' 件' : '',
        j.updated_at ? stamp(j.updated_at) : ''
      ].filter(Boolean);
      if (waiting && !running && j.next_attempt_at && (j.retry_scheduled || j.next_attempt_at > now)) {
        infoParts.push((paused ? '原计划 ' : '下次尝试 ') + stamp(j.next_attempt_at));
      }
      if (waiting && j.auto_deadline) infoParts.push('自动投递截止 ' + stamp(j.auto_deadline));
      if (isScoring && j.expires_at) infoParts.push('素材到期 ' + stamp(j.expires_at));

      const body = box('relay-stack relay-task-body', titleRow, note(infoParts.join(' · ')));
      if (j.error && j.error !== j.skip_reason && isScoring) body.append(note('最近错误 ' + j.error));
      const btns = actions();
      if (waiting && !paused && !running && !j.manual_boost) {
        btns.append(button('优先处理', () => queueControl('prioritize_job', j.id)));
      }
      if (isScoring) {
        btns.append(button(paused ? '恢复' : '暂停', () => data.act('queue_action', {id: j.id, op: paused ? 'resume' : 'pause'})));
      }
      if (!paused && !running && !(j.stage==='delivery' && state) && (retryableStatuses.includes(j.status) ||
          (j.stage === 'delivery' && j.status === 'delivery_failed') || (isScoring && j.last_error_code))) {
        btns.append(button('重试', () => data.act('queue_action', {id: j.id, op: 'retry'})));
      }
      if (waiting || isScoring || j.status === 'in_outbox') {
        btns.append(button('取消', () => data.act('queue_action', {id: j.id, op: 'cancel'}), dangerous));
      }
      taskList.append(box('relay-row', body, btns));
    }
    if (!items.length) empty(taskList, activeFilters.length ? '没有匹配筛选条件的队列任务。' : '暂无队列任务。');
  }

  listCard.append(head('任务明细', listStatus), filterRow, taskList);
  renderDynamic(qInitial);
  data.refreshQueue = () => loadQueue(false);
  data.reload = () => loadQueue(true);
  root.append(alertsBox, workersBox, controlsCard, metricsCard, sourceCard, summaryCard, listCard);
  return root;
}

export { queuePanel as queue };
