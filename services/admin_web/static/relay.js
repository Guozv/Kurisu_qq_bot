"use strict";
window.KurisuRelay = (() => {
  const U = window.KurisuUI;
  const {node, link, button, card, field, select, badge, empty, stamp, api, live} = U;
  const pages = [
    ['', '概览'], ['sources', '来源群'], ['library', '素材库'], ['review', '待审核'],
    ['rules', '转发规则'], ['models', '模型与额度'], ['preferences', '审美偏好'],
    ['compare', '模型对照'], ['queue', '处理队列'], ['deliveries', '投递记录'],
    ['picks', 'AI 精选'], ['blind', '模型盲测']
  ];
  const outboundModels = {gpt:'GPT 独立复评', qwen:'Qwen 独立复评', local:'本地规则', manual:'人工审核'};
  const intakeModels = {qwen:'Qwen（默认）', gpt:'GPT', paused:'暂停评分'};
  const queueLabels = {
    collected:'已采集', pending_intake:'等待初评', intake_done:'初评完成',
    pending_context:'等待上下文', pending_outbound:'等待复评', outbound_done:'复评完成',
    pending_delivery:'等待投递', in_outbox:'已进入 Outbox', sending:'发送中',
    sent:'已确认发送', partial_sent:'部分成功', intake_below:'初评未达标',
    category_mismatch:'分类不匹配', missing_context:'缺少上下文', outbound_below:'复评未达标',
    duplicate:'重复素材', waiting_quota:'等待额度',
    waiting_intake_quota:'等待入库额度', waiting_outbound_quota:'等待复评额度',
    waiting_delivery_quota:'等待目标群限流恢复', waiting_vision:'等待视觉恢复',
    model_unavailable:'模型暂不可用',
    excluded:'人工排除', revoked:'授权已撤销', expired:'素材已过期',
    delivery_failed:'投递失败', delivery_uncertain:'投递结果不确定',
    review_only:'仅供审阅', waiting_manual:'待人工审核', cancelled:'已取消'
  };
  const signalLabels = {
    like:'喜欢', dislike:'不喜欢', top_tier:'顶级好屎', not_funny:'不好笑',
    wrong_category:'分类错误', needs_context:'缺少上下文', manual_score:'人工评分', exclude:'排除'
  };
  const allCats = data => Object.values(data.categories || {}).flat();
  const href = key => '#groups/relay' + (key ? '/' + key : '');
  const kinds = {forward:'合并转发', image:'图片'};
  const supported = item => Object.hasOwn(kinds,item.kind);
  const lanes = {fun:'搞笑精选',art:'瑟图 · 二次元插画'};
  const scope = '只采集合并转发和纯图片消息（单图、多图、梗图、GIF）。跳过 QQ 商城表情和纯表情刷屏。普通群聊不单独入库，仅在选中需要上下文的截图后，临时提取关联讨论并匿名附上。';
  const standard = '只选笑点完整、离开原群也能看懂的内容。留意打包记录里的妙答、聊天截图、抽象帖子配神评、抽象梗图、搞笑新闻、长图、漫画和整活拼图。一句双关、图文错位或动图里的动作反差也能构成笑点。判决书、额度提醒等截图必须附上匿名关联讨论。排除反应表情、普通照片和壁纸。';
  const standards = {fun:standard,art:'只选非露骨的二次元插画，按画面质量、构图和创意评分，不要求有笑点。排除真人照片、露骨内容、聊天截图和表情包。'};
  const artScope = '瑟图只收非露骨二次元插画。请为每个来源群开启图片外发授权，使用支持视觉的模型，并单独选择目标群。';
  const staging = '素材库暂存候选，入库不代表入选。识别为表情包的素材会自动归档（仅用于模型测试），不进入素材库与转发流程；普通照片和壁纸仍可能暂存供筛选。';
  const autoReview = '选定 Qwen 并授权来源群使用模型后，新采集和手动补拉的素材会自动评分，不调用 GPT。图片需另行授权，每条最多发送 5 张预览图。';
  const reviewPolicy = '搞笑素材看笑点，插画单独看画面质量、构图和创意。排除素材后，已有分数会保留，未评分的不会再送给模型。';
  const reviewScope = '评分仅供审阅，与转发规则的筛选结果独立，不会触发发送。';
  const modelScope = '文字盲测只使用已打包的聊天记录。图片筛选还需来源群授权图片外发，且模型支持视觉处理。';
  const models = {qwen:'Qwen', gpt:'GPT'};
  const box = (cls, ...children) => {
    const el = node('div', undefined, cls);
    el.append(...children);
    return el;
  };
  const note = text => node('p', text, 'relay-note');
  const actions = (...items) => box('relay-actions', ...items);
  const head = (title, ...items) => box('relay-head', node('h2',title), ...items);
  const more = (key, label) => link(label, href(key), 'control-link');
  const primary = {primary:true};
  const dangerous = {danger:true};
  function check(parent, title, value=false) {
    const label = node('label', undefined, 'relay-check'), input = node('input');
    input.type = 'checkbox';
    input.checked = value;
    label.append(input, node('span', title));
    parent.append(label);
    return input;
  }
  function multi(parent, label, options, values=[]) {
    const group = node('fieldset', undefined, 'relay-options');
    group.append(node('legend', label));
    const list = box('relay-choices');
    group.append(list);
    parent.append(group);
    const inputs = options.map(([key,text]) => [key,check(list,text,values.includes(key))]);
    if (!inputs.length) list.append(note('暂无可选群聊'));
    return () => inputs.filter(([,input]) => input.checked).map(([key]) => key);
  }
  function modal(title) {
    const d = U.dialog(title);
    d.element.classList.add('relay-dialog');
    d.body.className = 'relay-stack';
    d.error.setAttribute('role','alert');
    d.action = (label, fn, style) => {
      const b = button(label, async () => {
        d.error.textContent = '';
        d.footer.inert = true;
        try {
          await fn();
        } catch (e) {
          d.error.textContent = e.message;
          d.error.scrollIntoView({block:'nearest'});
        } finally {
          d.footer.inert = false;
        }
      }, style);
      d.footer.append(b);
      return b;
    };
    return d;
  }
  function confirmAction(title, detail, label, fn, style=primary) {
    const d = modal(title);
    d.body.append(node('p',detail));
    return d.action(label, () => fn(d), style);
  }

  function photo(gid, id) {
    const img = node('img');
    img.alt = '素材图片';
    img.loading = 'lazy';
    img.src = '/api/workspace/relay/image/' + encodeURIComponent(gid) + '/' + encodeURIComponent(id);
    img.onerror = () => img.replaceWith(note('图片已失效'));
    const open = node('button', undefined, 'relay-photo');
    open.type = 'button';
    open.setAttribute('aria-label','放大图片');
    open.append(img);
    open.onclick = () => {
      const d = modal('查看图片');
      d.body.append(img.cloneNode());
    };
    return open;
  }
  function contextBlock(body, title, rows) {
    if (!rows?.length) return;
    const quote = node('blockquote',undefined,'relay-context');
    quote.append(note('匿名讨论 · '+title));
    for (const row of rows) quote.append(box('relay-part',note(row.speaker),node('p',row.text)));
    body.append(quote);
  }
  function content(item,anonymous=false) {
    const body = box('relay-content');
    if (item.context_required && !item.context) body.append(note('关联讨论已失效，这张截图不能单独发送。'));
    contextBlock(body,'截图前',item.context?.before);
    const speakers = new Map();
    for (const part of item.nodes) {
      const row = box('relay-part');
      if (anonymous && part.speaker) row.append(note(part.speaker));
      else if (item.kind === 'forward') {
        if (!speakers.has(part.speaker)) speakers.set(part.speaker,speakers.size+1);
        row.append(note('成员 ' + speakers.get(part.speaker)));
      }
      if (part.text) row.append(node('p',part.text));
      if (part.images.length) row.append(actions(...part.images.map(id => photo(item.gid,id))));
      body.append(row);
    }
    contextBlock(body,'截图后',item.context?.after);
    return body;
  }

  const statuses = {
    picked:'已选中', queued:'排队中', pending:'待发送', sending:'发送中', running:'处理中', sent:'已发送', done:'已完成',
    failed:'失败', uncertain:'送达未知', expired:'已过期', cancelled:'已取消', skipped:'跳过', trial:'试运行'
  };
  const status = key => badge(statuses[key] || key, ['sent','done'].includes(key), ['failed','uncertain','expired'].includes(key));
  const groupName = (data,id) => data.groups.find(g => g.id===id)?.name || id;
  const groupLabel = (data,id) => {
    const name = groupName(data,id);
    return name === id ? id : name + ' · ' + id;
  };
  const targets = data => data.groups.filter(g => g.joined && g.allowed).map(g => [g.id, groupLabel(data,g.id)]);
  const available = data => !!data.blind.model && !data.blind.running;
  const progress = blind => {
    const bar = node('progress');
    bar.max = blind.total;
    bar.value = blind.voted;
    bar.setAttribute('aria-label','盲测投票进度');
    return box('relay-progress', box('relay-head',node('strong','已投票 ' + blind.voted + ' / ' + blind.total),
      note('已生成 ' + blind.ready + ' 组 · 待投 ' + (blind.ready-blind.voted) + ' 组')), bar);
  };
  function deliveries(data, limit) {
    const list = card('');
    list.append(head(limit?'最近投递':'投递记录', limit ? more('deliveries','全部记录') : note('按目标群显示实际回执')));
    for (const item of data.deliveries.slice(0,limit)) {
      const row = box('relay-stack',node('strong',groupName(data,item.gid) + ' → ' + groupName(data,item.target)),
        note(stamp(item.at) + ' · ' + item.count + ' 条'));
      if (item.error) row.append(node('p',item.error,'relay-warning'));
      list.append(box('relay-row',row,status(item.status)));
    }
    if (!data.deliveries.length) list.append(note('暂无投递。发送后可在这里核对每个目标群的回执。'));
    return list;
  }
  function jobs(data) {
    const list = card('后台任务');
    const labels = {backfill:'历史补拉', probe:'模型探测', blind_start:'盲测', trial:'规则试运行', send:'手动发送'};
    for (const job of data.jobs) {
      list.append(box('relay-row',box('',node('strong',labels[job.action] || job.action),
        note(stamp(job.at) + ' · ' + job.message)),status(job.status)));
    }
    if (!data.jobs.length) list.append(note('暂无后台任务'));
    return list;
  }
  function overview(data) {
    const stats = data.stats, blind = data.blind;
    const funnel = data.funnel || {}, quota = data.quota || {}, gptQ = quota.gpt || {};
    const v2 = data.v2 || {};
    const metrics = box('relay-metrics');
    for (const [label,value,key] of [
      ['今日采集',stats.today_collected,'library'],
      ['初评完成',funnel.intake_completed ?? stats.today_scored,'library'],
      ['初筛通过率',(funnel.intake_pass_rate ?? 0)+'%','queue'],
      ['复评完成',funnel.outbound_completed ?? 0,'compare'],
      ['等待复评',funnel.pending_outbound ?? 0,'queue'],
      ['今日发送',stats.today_sent,'deliveries'],
      ['今日跳过',stats.today_skipped ?? 0,''],
      ['GPT 用量',(gptQ.requests ?? 0)+' / '+(gptQ.daily_limit ?? 30),'models'],
      ['Qwen 状态',data.probe?.available ? '在线' : '待检测','models']
    ]) {
      const metric = key ? link('',href(key),'') : node('button');
      if (!key) {
        metric.type = 'button';
        metric.onclick = () => decisionHistory(data);
      }
      metric.append(node('span',label,'relay-note'),node('strong',typeof value === 'number' ? value.toLocaleString('zh-CN') : value));
      metrics.append(metric);
    }
    const storage = stats.bytes<1048576 ? Math.ceil(stats.bytes/1024)+' KB' : (stats.bytes/1048576).toFixed(1)+' MB';
    metrics.append(note('本地预筛跳过 '+Number(stats.prefiltered ?? 0).toLocaleString('zh-CN')+' 条候选 · 今日跳过 '+Number(stats.today_skipped ?? 0).toLocaleString('zh-CN')+' · 素材库容量 '+storage+' / 2 GiB · 模式 '+(v2.enabled?'V2 双阶段':'V1 兼容')));
    const funnelCard = card('');
    funnelCard.classList.add('relay-stack');
    funnelCard.append(head('素材处理漏斗',more('queue','查看队列')));
    const jc = funnel.job_counts || {};
    const stages = [
      ['等待初评',jc.pending_intake || 0],['等待上下文',jc.pending_context || 0],
      ['等待复评',funnel.pending_outbound || 0],['待人工审核',funnel.pending_manual || 0],
      ['初评未达标',jc.intake_below || 0],['分类不匹配',jc.category_mismatch || 0],
      ['缺少上下文',jc.missing_context || 0],['复评未达标',jc.outbound_below || 0],
      ['等待额度',jc.waiting_quota || 0],['仅供审阅',funnel.review_only || 0]
    ];
    const grid = box('relay-funnel');
    for (const [label,cnt] of stages) grid.append(box('relay-funnel-cell',node('span',label,'relay-note'),node('strong',String(cnt))));
    funnelCard.append(grid);
    if (funnel.skip_reasons?.length) {
      const reasons = box('relay-actions');
      for (const r of funnel.skip_reasons.slice(0,6)) reasons.append(badge(r.reason+' ('+r.count+')'));
      funnelCard.append(reasons);
    }
    const sources = data.sources.filter(s => s.enabled).length;
    const rules = data.rules.filter(r => r.enabled).length;
    const setup = card('');
    setup.append(head('跨群转发',badge(!available(data) && !v2.enabled?'禁止发送':rules?'自动转发已开启':'自动转发已关闭',!!rules && (available(data) || v2.enabled))),note(scope));
    const steps = [
      ['sources','来源群',sources ? sources+' 个群已开启采集' : '确认群成员知情并授权后开启采集'],
      ['library','素材库','已暂存 '+stats.count+' 件候选 · '+storage+' · 入库不代表入选'],
      ['models','模型与额度','入库 '+(intakeModels[v2.intake_model]||'Qwen')+' · 默认出库 '+(outboundModels[v2.default_outbound_model]||'GPT')],
      ['rules','转发规则',rules?rules+' 条规则已启用':'试运行只看效果，手动启用后才会正式筛选']
    ];
    for (const [key,title,description] of steps) {
      const row = link('',href(key),'relay-step');
      row.append(node('strong',title),note(description),node('span','›'));
      setup.append(row);
    }
    const test = card('');
    test.classList.add('relay-stack');
    test.append(head('Qwen 与 GPT',more('blind','查看盲测')),progress(blind),
      note(blind.report || '盲测期间仅比较结果，不向任何群发送。'));
    return box('relay-stack',metrics,funnelCard,box('relay-columns',setup,box('relay-stack',test,deliveries(data,3))),jobs(data));
  }

  function sourceEditor(data,gid,s) {
    const d = modal('采集授权');
    d.body.append(node('strong',groupLabel(data,gid)),
      note(scope),note('持续收集新素材，历史需手动补拉。最多暂存 72 小时。采集不改变群聊授权，也不会自动启用转发。'));
    const consent = check(d.body,'我已告知群成员采集及跨群使用范围，并取得授权');
    d.body.append(node('strong','模型授权（可选）'),note('不勾选时仅在本地采集。文字筛选只用已打包的聊天记录。变更授权或暂停会停用相关规则。'));
    const text = check(d.body,'允许向 Qwen 与 GPT 发送脱敏文字进行筛选',s?.models);
    const images = check(d.body,'允许向 Qwen 与 GPT 发送图片进行筛选',s?.images);
    text.onchange = () => {
      images.disabled = !text.checked;
      if (!text.checked) images.checked = false;
    };
    text.onchange();
    d.body.append(note('图片可能包含可识别的昵称、头像和水印，无法保证自动去除。'),
      node('strong','素材库自动评分'),note(autoReview),note(reviewPolicy),note(reviewScope));
    const save = d.action(s?.enabled?'保存授权':'确认开启', () => data.act('source',{
      gid,rev:s?.rev || 0,enabled:true,models:text.checked,images:images.checked,confirmed:consent.checked
    },d),primary);
    save.disabled = true;
    consent.onchange = () => { save.disabled = !consent.checked; };
  }
  function backfill(data,gid) {
    const d = modal('补拉历史消息');
    d.body.append(node('strong',groupLabel(data,gid)),note(scope),note('补拉素材可用于盲测和试运行，不触发自动转发。'),note(autoReview));
    const count = select(d.body,'消息数量','count',[50,100,200,500].map(n => [String(n),'最近 '+n+' 条']));
    d.action('开始补拉',() => data.act('backfill',{gid,count:Number(count.value)},d),primary);
  }
  function sources(data) {
    const panel = card('');
    const refresh = button('刷新群目录',() => U.job('ui.refresh',{kind:'groups',force:true}));
    panel.append(head('来源群',refresh),note(scope),note('仅限已加入的群。开启或变更授权请先刷新群目录，并在 5 分钟内确认。仅采集模式不会授权机器人在群里聊天。'));
    const search = field(panel,'','query','','search');
    search.placeholder = '搜索来源群名或群号';
    search.setAttribute('aria-label',search.placeholder);
    const rows = box('');
    const groups = new Set([...data.sources.map(s => s.gid),...data.groups.filter(g => g.joined).map(g => g.id)]);
    const render = () => {
      rows.replaceChildren();
      for (const gid of groups) {
        const title = groupLabel(data,gid);
        if (!title.toLowerCase().includes(search.value.trim().toLowerCase())) continue;
        const group = data.groups.find(g => g.id===gid);
        const s = data.sources.find(item => item.gid===gid);
        const collecting = s?.enabled && group?.joined;
        const src = box('',actions(node('h3',title),badge(collecting?'采集中':s?'已暂停':'未开启',collecting)));
        const extra = [group?.joined ? (group.allowed?'已授权群':'仅采集') : '待核对群成员身份'];
        if (s) extra.push('模型外发 · '+([s.models?'文字':'',s.images?'图片':''].filter(Boolean).join('、') || '关闭'));
        src.append(note(extra.join('　')));
        if (s?.report) src.append(note(s.report));
        const buttons = actions();
        if (group?.joined) buttons.append(button(s?.enabled?'管理授权':'开启采集',() => sourceEditor(data,gid,s),s?.enabled?{}:primary));
        if (s?.enabled) {
          buttons.append(button('补拉历史',() => backfill(data,gid),{disabled:!group?.joined}),
            button('暂停采集',() => confirmAction('暂停采集','暂停「'+title+'」会停用相关规则并取消待发消息，保留已有素材。',
              '确认暂停',d => data.act('source',{gid,rev:s.rev,enabled:false,models:s.models,images:s.images,confirmed:true},d))));
        }
        if (s) buttons.append(button('撤权并清空',() => confirmAction('撤权并清空','停止采集「'+title+'」并永久删除该群素材？',
          '确认清空', d => data.act('clear',{gid,rev:s.rev,confirmed:true},d),dangerous),dangerous));
        rows.append(box('relay-row',src,buttons));
      }
      if (!rows.childElementCount) empty(rows,'没有匹配的来源群。请核对群名或刷新群目录。');
    };
    search.oninput = render;
    panel.append(rows);
    render();
    return panel;
  }

  function canSend(data,items) {
    return available(data) && items.length===1 && (!items[0].context_required || !!items[0].context) && supported(items[0]) && !items[0].excluded && !items[0].archived && !items[0].incomplete &&
      data.sources.some(s => s.enabled && s.gid===items[0].gid);
  }
  function preview(data,item,pick) {
    const d = modal('选择目标群');
    const heading = pick ? lanes[pick.lane || 'fun']+' · '+(pick.category || kinds[item.kind]) : '素材库 · 未分类';
    d.body.append(node('strong',heading));
    const dest = multi(d.body,'已加入且已授权的目标群（最多 10 个）',targets(data).filter(([id]) => id!==item.gid));
    d.body.append(note('这是手动发送，请自行核对内容和目标群。'),note(item.kind==='forward'?'仅发送这份打包好的聊天记录。':'已标记的上下文截图会附上匿名讨论。请检查图内昵称和水印。'));
    d.action('生成预览',async () => {
      const groups = dest();
      if (!groups.length || groups.length>10) throw new Error('请选择 1 至 10 个目标群。');
      const body = {ids:[item.id],targets:groups};
      if (pick) body.pick_id = pick.id;
      const result = await data.post('preview',body);
      if (!d.element.open) return;
      if (result.items.length!==1) throw new Error('一次只能发送一件素材，请重新选择。');
      const context = result.items[0].context;
      if ((pick?.category==='上下文截图' || item.context) &&
          ![...(context?.before || []),...(context?.after || [])].some(row => row.text?.trim())) {
        throw new Error('缺少关联讨论，这张截图不能单独发送。');
      }
      d.element.querySelector('h2').textContent = '核对匿名内容';
      d.body.replaceChildren(node('strong',heading+' → '+result.targets.map(id => groupLabel(data,id)).join('、')),
        note(result.message),content(result.items[0],true));
      d.footer.replaceChildren();
      d.action('确认发送',() => data.act('send',{token:result.token,confirmed:true},d),primary);
    },primary);
  }
  function reviewLine(review) {
    const scored = review?.status==='scored' && Number.isFinite(review.score);
    const status = review?.status==='excluded' ? '已跳过评分' :
      review?.status==='unavailable' ? '评分不可用' : '未评分';
    const line = box('relay-review',scored ? node('strong',review.score+' 分') : badge(status));
    if (review) {
      if (review.category) line.append(node('span',review.category));
      if (review.reason) line.append(note(review.reason));
      if (Number.isInteger(review.views)) line.append(note('预览 '+review.views+' 张'));
      if (review.at) line.title = '本轮审阅时间（北京时间） '+stamp(review.at);
    }
    return line;
  }
  function scoreBar(label, score, reason='', modelLabel='') {
    const wrap = box('relay-score-row');
    const valid = Number.isInteger(score);
    const bar = node('div', undefined, 'relay-bar');
    const fill = node('div', undefined, 'relay-bar-fill');
    fill.style.width = valid ? Math.max(0, Math.min(100, score))+'%' : '0%';
    bar.append(fill);
    wrap.append(
      node('span', (modelLabel ? modelLabel+' ' : '')+label, 'relay-note'),
      node('strong', valid ? score+' 分' : '未评分'),
      bar,
      reason ? note(reason) : node('span','')
    );
    return wrap;
  }
  function itemDetailModal(data, item) {
    const d = modal('素材评分详情');
    const meta = box('relay-stack');
    if (item.intake) {
      meta.append(node('strong','入库初评 · '+(models[item.intake.model]||item.intake.model)+(item.intake.legacy?'（旧版）':'')),
        note([item.intake.category,item.intake.primary_category,'置信度 '+(item.intake.confidence??'—'),'提示词 '+item.intake.prompt_version].filter(Boolean).join(' · ')),
        note('描述：'+(item.intake.description||'—')),
        note('搞笑 '+item.intake.humor_score+' / 插画 '+item.intake.art_score+' / 质量 '+item.intake.quality_score),
        note('理由：'+(item.intake.reason||item.intake.error||'—')));
      if (item.intake.tags?.length) meta.append(actions(...item.intake.tags.map(t => badge(t))));
    }
    if (item.outbound) {
      meta.append(node('strong','出库复评 · '+(models[item.outbound.model]||item.outbound.model)),
        note([item.outbound.category,item.outbound.score+' 分',item.outbound.recommend?'推荐转发':'不推荐','置信度 '+(item.outbound.confidence??'—')].join(' · ')),
        note('理由：'+(item.outbound.reason||item.outbound.error||'—')));
    }
    if (item.queue) {
      meta.append(note('队列状态：'+(queueLabels[item.queue.status]||item.queue.status)+(item.queue.skip_reason?' · '+item.queue.skip_reason:'')+(item.queue.error?' · '+item.queue.error:'')));
    }
    d.body.append(meta, content(item));
  }
  function feedbackScoreDialog(data, item) {
    const d = modal('人工评分');
    const score = field(d.body,'人工评分（0-100 整数）','manual_score',item.manual_score ?? '80','number');
    score.min = 0; score.max = 100;
    const reason = field(d.body,'备注（可选，最多 100 字）','note','');
    reason.maxLength = 100;
    d.action('保存人工评分',() => {
      const val = Number(score.value);
      if (!Number.isInteger(val) || val<0 || val>100) throw new Error('请输入 0 至 100 的整数。');
      return data.act('feedback',{item_id:item.id,signal:'manual_score',manual_score:val,note:reason.value.trim()},d);
    },primary);
  }
  function rescoreDialog(data, item) {
    const d = modal('重新评分');
    const v2 = data.v2 || {};
    const curOut = v2.default_outbound_model === 'qwen' ? 'qwen' : 'gpt';
    const mode = select(d.body,'选择重评方式','mode',[
      ['qwen_intake','Qwen 重新评分（不消耗 GPT 额度）'],
      ['gpt_intake','GPT 重新评分（预估 1 次 GPT 请求）'],
      ['outbound','使用当前出库模型复评（'+(models[curOut]||curOut)+'，预估 1 次请求）'],
      ['compare','Qwen 与 GPT 对照评分（预估 Qwen 1 次 + GPT 1 次）']
    ],'qwen_intake');
    const estNote = note('');
    const updateEst = () => {
      const m = mode.value;
      estNote.textContent = m === 'qwen_intake' ? '预计请求：Qwen 1 次 · GPT 0 次。仅更新评分，不会自动发送。'
        : m === 'gpt_intake' ? '预计请求：GPT 1 次（计入独立额度）。仅更新评分，不会自动发送。'
        : m === 'outbound' ? '预计请求：'+(models[curOut]||curOut)+' 1 次。仅更新评分，不会自动发送。'
        : '预计请求：Qwen 1 次 + GPT 1 次（GPT 计入独立额度）。仅更新评分，不会自动发送。';
    };
    mode.onchange = updateEst;
    updateEst();
    d.body.append(estNote);
    d.action('确认入队',() => {
      const m = mode.value;
      const payload = m === 'qwen_intake' ? {ids:[item.id],stage:'intake',model:'qwen',confirmed:true}
        : m === 'gpt_intake' ? {ids:[item.id],stage:'intake',model:'gpt',confirmed:true}
        : m === 'outbound' ? {ids:[item.id],stage:'outbound',model:curOut,confirmed:true}
        : {ids:[item.id],stage:'compare',model:'gpt',confirmed:true};
      return data.act('rescore',payload,d);
    },primary);
  }
  function catchupDialog(data) {
    const enabledRules = (data.rules || []).filter(r => r.enabled && (r.targets || []).length);
    if (!enabledRules.length) {
      U.notice('请先启用至少一条包含目标群的转发规则。', true);
      return;
    }
    const d = modal('补发未发素材');
    const form = box('relay-stack');
    d.body.append(form);
    form.append(note('只补发素材库中尚未发往目标群、且达到规则门槛的合格素材（自动排除已归档表情包、人工排除、缺上下文及近 7 天重复内容）。'));
    const ruleSel = select(form, '转发规则', 'rule_id', enabledRules.map(r => [r.id, r.name+'（'+(lanes[r.lane]||'搞笑')+' ≥ '+r.threshold+'）']), enabledRules[0].id);
    const targetWrap = box('');
    form.append(targetWrap);
    let targetSel = select(targetWrap, '目标群', 'target', (enabledRules[0].targets || []).map(t => [String(t), groupLabel(data, t)]));
    const previewBox = card('');
    form.append(previewBox);
    let curPreview = null;
    const confirmBtn = d.action('确认开始补发', async () => {
      if (!curPreview || !curPreview.count) return;
      await data.act('catchup_start', {
        rule_id: curPreview.rule_id,
        rule_rev: curPreview.rule_rev,
        target: curPreview.target,
        confirmed: true,
      }, d);
    }, primary);
    confirmBtn.disabled = true;

    async function refreshPreview() {
      previewBox.replaceChildren(note('正在统计达标未发素材…'));
      confirmBtn.disabled = true;
      curPreview = null;
      try {
        const res = await api('relay/catchup-preview?' + new URLSearchParams({rule_id: ruleSel.value, target: targetSel.value}));
        if (!live(data.token)) return;
        curPreview = res;
        const sk = res.skipped || {};
        const skippedLine = [
          sk.already_sent ? '已发 '+sk.already_sent : '',
          sk.duplicate ? '重复 '+sk.duplicate : '',
          sk.below_threshold ? '未达标 '+sk.below_threshold : '',
          sk.category_mismatch ? '分类不符 '+sk.category_mismatch : '',
          sk.missing_context ? '缺上下文 '+sk.missing_context : '',
          sk.excluded_or_stopped ? '排除/停发 '+sk.excluded_or_stopped : '',
          sk.unscored ? '未评分 '+sk.unscored : '',
        ].filter(Boolean).join(' · ') || '无';
        previewBox.replaceChildren(
          node('strong', '可补发 '+res.count+' 条达标未发素材'),
          note('目标群：'+groupLabel(data, res.target)+' · 门槛：'+(lanes[res.lane]||'搞笑')+' ≥ '+res.threshold+' 分'),
          note('节奏：每条间隔 60 秒，遵守每小时上限 '+res.hourly+' 批/小时，预计耗时约 '+res.estimated_minutes+' 分钟。'),
          note('已跳过：'+skippedLine),
        );
        confirmBtn.disabled = !res.count;
      } catch (e) {
        previewBox.replaceChildren(note('统计失败：'+e.message));
      }
    }
    ruleSel.onchange = () => {
      const r = enabledRules.find(x => x.id === ruleSel.value) || enabledRules[0];
      targetWrap.replaceChildren();
      targetSel = select(targetWrap, '目标群', 'target', (r.targets || []).map(t => [String(t), groupLabel(data, t)]));
      targetSel.onchange = refreshPreview;
      refreshPreview();
    };
    targetSel.onchange = refreshPreview;
    refreshPreview();
  }

  function catchupBanners(data) {
    const active = Object.values(data.catchup || {}).filter(j => j && j.active);
    if (!active.length) return [];
    return active.map(j => {
      const boxEl = card('');
      const headRow = actions(
        badge('补发中', true),
        node('strong', (j.rule_name || '规则') + ' → ' + groupName(data, j.target)),
        note('已入队 ' + (j.sent_count || 0) + ' / ' + (j.queued_total || 0) + ' 条（跳过 ' + (j.skipped_count || 0) + ' 条）'),
        button('停止补发', () => confirmAction('停止补发', '确认停止往群 ' + groupName(data, j.target) + ' 的补发队列？已入队的消息不受影响。', '停止补发',
          d => data.act('catchup_cancel', {target: String(j.target), confirmed: true}, d), dangerous), {danger: true})
      );
      boxEl.append(headRow);
      if (j.last_message) boxEl.append(note(j.last_message));
      return boxEl;
    });
  }

  function fixCategoryDialog(data, item) {
    const d = modal('修正素材分类');
    const opts = allCats(data).map(c => [c,c]);
    const cat = select(d.body,'正确分类','category',opts.length?opts:[['抽象梗图','抽象梗图']],item.intake?.category || '');
    const reason = field(d.body,'备注（可选）','note','');
    reason.maxLength = 100;
    d.action('保存分类修正',() => data.act('feedback',{item_id:item.id,signal:'wrong_category',corrected_category:cat.value,note:reason.value.trim()},d),primary);
  }
  async function library(data) {
    const filters = card('');
    filters.classList.add('relay-stack');
    const controls = box('relay-filters');
    const gid = select(controls,'来源群','gid',[['','全部来源'],...data.sources.map(s => [s.gid,groupLabel(data,s.gid)])]);
    const kind = select(controls,'消息类型','kind',[['','全部类型'],...Object.entries(kinds)]);
    const catList = [...new Set(['聊天截图','梗图','抽象梗图','神评论','搞笑新闻','长图','漫画','整活拼图','动态梗图','上下文截图','事件截图','通知截图','文书截图','插画','二次元插画','普通图片','普通照片','普通截图','反应表情','合并转发',...allCats(data)])];
    const category = select(controls,'评分分类','category',[['','全部分类'],...catList.map(c => [c,c])]);
    const intakeModel = select(controls,'入库模型','intake_model',[['','全部'],['qwen','Qwen'],['gpt','GPT']]);
    const outboundModel = select(controls,'出库模型','outbound_model',[['','全部'],['gpt','GPT'],['qwen','Qwen'],['local','本地规则'],['manual','人工审核']]);
    const divFilter = select(controls,'状态/分歧','special',[
      ['','全部素材'],['high','评分分歧 ≥20'],['qwen_high','Qwen 高 / GPT 低'],['gpt_high','GPT 高 / Qwen 低'],
      ['sent','已发送'],['unsent','未发送'],['context','需要上下文'],['excluded','已人工排除'],
      ['failed','失败/异常'],['archived','已归档表情包（仅测模型）']
    ]);
    const query = field(controls,'关键词','query','','search');
    query.maxLength = 80;
    query.placeholder = '内容或昵称';
    const sort = select(controls,'排序','sort',[
      ['recent','最新入库'],['intake_desc','初评最高'],['outbound_desc','复评最高'],
      ['manual_desc','人工评分最高'],['divergence_desc','评分分歧最大'],
      ['score_desc','旧版分数高→低'],['score_asc','旧版分数低→高']
    ],'recent');
    const summary = node('strong');
    summary.setAttribute('role','status');
    const panel = box('relay-grid');
    const tools = box('relay-tools');
    const nav = box('relay-head');
    let seq = 0;
    async function load(offset) {
      const request = ++seq;
      const params = new URLSearchParams({
        gid:gid.value,kind:kind.value,category:category.value,
        intake_model:intakeModel.value,outbound_model:outboundModel.value,
        query:query.value.trim(),sort:sort.value,offset,limit:40
      });
      if (['high','qwen_high','gpt_high'].includes(divFilter.value)) params.set('divergence',divFilter.value);
      if (['sent','unsent'].includes(divFilter.value)) params.set('delivery_status',divFilter.value);
      if (divFilter.value==='context') params.set('context_only','true');
      if (divFilter.value==='excluded') params.set('excluded_only','true');
      if (divFilter.value==='failed') params.set('failed_only','true');
      if (divFilter.value==='archived') params.set('archived_only','true');
      const {items:rows,total,reviewed=0} = await api('relay/items?'+params);
      const items = rows.filter(supported);
      if (!live(data.token) || request!==seq) return;
      if (offset && !items.length) return load(0);
      summary.textContent = (divFilter.value==='archived' ? '已归档表情包（仅测模型） ' : (data.v2?.enabled ? '已评分 ' : 'Qwen 已评分 '))+reviewed+' / '+total+' 条';
      panel.replaceChildren();
      let anchor = -1;
      const boxes = items.map((item,index) => {
        const row = node('article',undefined,'relay-item relay-card');
        const meta = actions();
        const input = check(meta,'第 '+(index+1)+' 条');
        meta.append(badge(kinds[item.kind]),node('strong',groupName(data,item.gid)),
          note([item.name,stamp(item.at)].filter(Boolean).join(' · ')));
        if (item.historical) meta.append(badge('历史'));
        if (item.archived) meta.append(badge('已归档 · 仅测模型',false,true));
        if (item.excluded) meta.append(badge('已排除',false,true));
        if (item.incomplete) meta.append(badge('内容不全，仅预览',false,true));
        if (item.queue?.status) meta.append(badge(queueLabels[item.queue.status]||item.queue.status,item.queue.status==='sent',['model_unavailable','delivery_failed','delivery_uncertain','missing_context'].includes(item.queue.status)));
        input.onclick = e => {
          if (e.shiftKey && anchor>=0) range(anchor,index);
          anchor = index;
          update();
        };
        const scores = box('relay-scores');
        const ia = item.intake, oa = item.outbound;
        if (ia) {
          const tagLine = [ia.category,...(ia.tags||[])].filter(Boolean).join(' · ');
          if (tagLine) scores.append(node('strong',tagLine));
          scores.append(scoreBar('初评'+(ia.legacy?'(旧)':''),ia.score,ia.reason||ia.error,models[ia.model]||ia.model));
        } else {
          scores.append(reviewLine(item.review));
        }
        if (oa) scores.append(scoreBar('复评',oa.score,oa.reason||oa.error,models[oa.model]||oa.model));
        scores.append(scoreBar('人工',item.manual_score ?? null,item.feedback?.map(f=>signalLabels[f.signal]||f.signal).join('、')||''));
        const quick = actions(
          button('喜欢',() => data.act('feedback',{item_id:item.id,signal:'like'})),
          button('不喜欢',() => data.act('feedback',{item_id:item.id,signal:'dislike'})),
          button('顶级好屎',() => data.act('feedback',{item_id:item.id,signal:'top_tier'})),
          button('不好笑',() => data.act('feedback',{item_id:item.id,signal:'not_funny'})),
          button('修正分类',() => fixCategoryDialog(data,item)),
          button('缺少上下文',() => data.act('feedback',{item_id:item.id,signal:'needs_context'})),
          button('人工评分',() => feedbackScoreDialog(data,item)),
          button('重新评分',() => rescoreDialog(data,item)),
          button('详情',() => itemDetailModal(data,item)),
          button('手动发送',() => preview(data,item),{disabled:!canSend(data,[item])})
        );
        row.append(meta,content(item),scores,quick);
        panel.append(row);
        return input;
      });
      function range(start,end) {
        const section = boxes.slice(Math.min(start,end),Math.max(start,end)+1);
        section.forEach(input => { input.checked = true; });
      }
      function update() {
        const picked = items.filter((item,i) => boxes[i].checked);
        const ids = picked.map(i => i.id);
        const disabled = !picked.length;
        const restore = !disabled && picked.every(i => i.excluded);
        tools.replaceChildren(node('strong','已选 '+ids.length+' / '+total+' 条'),
          button('连续选择',() => {
            range(boxes.findIndex(i => i.checked),boxes.findLastIndex(i => i.checked));
            update();
          },{disabled:ids.length<2}),
          button('取消选择',() => { boxes.forEach(input => { input.checked = false; }); anchor = -1; update(); },{disabled}),
          button(restore?'恢复':'排除',() => data.act('exclude',{ids,excluded:!restore}),{disabled}),
          button('删除',() => confirmAction('删除素材','永久删除所选 '+ids.length+' 条素材？','确认删除',
            d => data.act('delete',{ids,confirmed:true},d),dangerous),{danger:true,disabled}),
          button('预览发送',() => preview(data,picked[0]),{primary:true,disabled:!canSend(data,picked)}));
      }
      update();
      if (!items.length) empty(panel,gid.value || kind.value || category.value || query.value.trim()
        ? '没有匹配的素材。请更改来源群、类型、评分分类或关键词。'
        : '暂无暂存素材。请先在来源群开启采集，等待新的合并转发或图片，也可手动补拉。');
      nav.replaceChildren(button('上一页',() => load(offset-40),{disabled:!offset}),
        note('第 '+(offset/40+1)+' 页 · 共 '+total+' 条'),button('下一页',() => load(offset+40),{disabled:offset+40>=total}));
      data.reload = () => load(offset);
    }
    const search = button('筛选',() => load(0),primary);
    controls.append(search,button('重新加载',() => data.reload()));
    const catchupBtn = button('补发未发素材',() => catchupDialog(data));
    controls.append(catchupBtn);
    sort.onchange = () => load(0).catch(e => { if (live(data.token)) U.notice(e.message,true); });
    query.onkeydown = e => { if (e.key==='Enter' && !e.isComposing) search.click(); };
    const v2On = !!data.v2?.enabled;
    const dynAutoReview = v2On
      ? '当前已启用 V2 双阶段筛选：入库模型为 '+(intakeModels[data.v2?.intake_model]||'Qwen')+'，默认出库模型为 '+(outboundModels[data.v2?.default_outbound_model]||'GPT')+'。GPT 调用计入独立额度上限。'
      : autoReview;
    const dynReviewScope = v2On
      ? '初评结果由启用规则共享使用；历史补拉与人工重评仅更新评分，不会触发自动发送。'
      : reviewScope;
    const help = node('details');
    help.append(node('summary','自动评分与素材管理说明'),box('relay-stack',note(dynAutoReview),note(reviewPolicy),
      note(staging),note('一次只能预览发送一件素材。勾选首尾后点「连续选择」可批量排除、恢复或删除。')));
    filters.append(head('素材库',more('sources','管理来源群')),controls,actions(summary,note(dynReviewScope)),help);
    if (!available(data)) filters.append(more('blind','完成盲测并选定模型后可发送'));
    await load(0);
    return box('relay-stack',...catchupBanners(data),filters,tools,panel,nav);
  }

  function ruleEditor(data,r={}) {
    const d = modal(r.id?'编辑规则':'新建规则');
    const form = node('form',undefined,'relay-stack');
    form.onsubmit = e => e.preventDefault();
    d.body.append(form);
    Object.assign(field(form,'规则名称','name',r.name),{required:true,maxLength:48});
    const lane = select(form,'精选分类','lane',Object.entries(lanes),r.lane || 'fun');
    form.append(note('同一来源群可分别建两条规则。切换分类会清空目标群并关闭自动转发。'));
    const src = data.sources.map(s => [s.gid,groupLabel(data,s.gid)+(s.enabled?'':'（暂停）')]);
    const from = multi(form,'来源群',src,r.sources);
    const destinations = box('');
    form.append(destinations);
    let to = multi(destinations,'目标群',targets(data),r.targets);
    const pair = () => { const row = box('relay-fields'); form.append(row); return row; };
    function number(parent,label,key,value,min,max) {
      const input = field(parent,label,key,r[key] ?? value,'number');
      input.min = min;
      if (max!=null) input.max = max;
      input.required = true;
    }
    const scoring = pair();
    const model = select(scoring,'筛选模型','model',Object.entries(models),r.model || data.blind.model);
    const outModel = select(scoring,'出库方式（V2）','outbound_model',Object.entries(outboundModels),r.outbound_model || data.v2?.default_outbound_model || 'gpt');
    const thrRow = pair();
    number(thrRow,'入库初筛门槛','intake_threshold',50,0,100);
    number(thrRow,'最终发送门槛','threshold',75,1,100);
    const v2Opts = pair();
    number(v2Opts,'自动发送最大素材年龄（小时）','max_auto_age_hours',6,1,72);
    const ctxOn = check(form,'启用上下文补充（需关联讨论的截图）',r.context_enabled ?? true);
    const prefOn = check(form,'允许使用主人审美偏好样例',r.preferences_enabled ?? true);
    const ocr = check(form,'启用图片 OCR（本地识别图中文字）',r.image_ocr ?? true);
    const ocrNote = note('');
    form.append(ocrNote,note('多图和动图每次最多向模型提供 5 张预览。入选后整组发送原素材，包括模型没有看到的图片和动图帧。'));
    const fallback = check(form,'Qwen 仅支持文字时，允许将纯图发给 GPT',r.gpt_images);
    const updateImages = () => {
      ocrNote.textContent = ocr.checked
        ? '本地识别可能漏掉敏感文字。请只选择已获授权的来源群。'
        : '图片 OCR 已关闭。本地不会识别或拦截图中的敏感文字，预览会交给所选模型。无法使用 GPT 兜底。';
      fallback.parentElement.hidden = model.value!=='qwen';
      fallback.disabled = !ocr.checked;
      if (fallback.disabled) fallback.checked = false;
    };
    model.onchange = ocr.onchange = updateImages;
    updateImages();
    const text = field(form,'自然语言筛选标准','standard',r.standard ?? standards[lane.value],'textarea');
    text.maxLength = 600;
    text.rows = 5;
    const typePanel = box(''), guidance = note('');
    form.append(typePanel,guidance);
    const types = multi(typePanel,'素材类型（不选则两类都收）',Object.entries(kinds),r.lane==='art'?[]:r.kinds);
    form.append(note('以下筛选项留空则不限，多项用逗号分隔。关键词命中任一项即可，屏蔽词优先。'));
    const people = pair(), words = pair();
    const lists = [
      [people,'只看这些 QQ 号','include'],[people,'排除 QQ 号','exclude'],[words,'包含关键词','keywords'],
      [words,'屏蔽关键词','blocked'],[form,'允许的域名（含子域名）','domains']
    ];
    for (const [parent,label,key] of lists) field(parent,label,key,(r[key] || []).join('，'));
    number(form,'同一素材最少出现次数','repeats',0,0,999);
    form.append(note('时段使用北京时间，起止相同表示全天。'));
    const times = pair(), limits = pair();
    field(times,'开始时间','start',r.start || '00:00','time').required = true;
    field(times,'结束时间','end',r.end || '00:00','time').required = true;
    number(limits,'发送延迟（秒）','delay',60,60,3600);
    number(limits,'每个目标群每小时最多批次','hourly',6,1,30);
    const enabled = check(form,'保存后启用自动转发',r.enabled);
    const gate = () => {
      enabled.disabled = !available(data) || model.value!==data.blind.model || (r.id && lane.value!==(r.lane || 'fun'));
      if (enabled.disabled) enabled.checked = false;
    };
    model.addEventListener('change',gate);
    const drafts = {...standards};
    const ocrDrafts = {fun:true,art:false};
    let current = lane.value;
    const displayLane = () => {
      text.placeholder = standards[lane.value];
      typePanel.hidden = lane.value==='art';
      guidance.textContent = lane.value==='art' ? artScope : modelScope;
      gate();
    };
    lane.onchange = () => {
      drafts[current] = text.value;
      ocrDrafts[current] = ocr.checked;
      current = lane.value;
      text.value = drafts[current];
      if (!r.id) ocr.checked = ocrDrafts[current];
      updateImages();
      destinations.replaceChildren();
      to = multi(destinations,'目标群',targets(data));
      enabled.checked = false;
      d.error.textContent = '';
      displayLane();
    };
    displayLane();
    form.append(note('只有完成 20 组盲测且使用选定模型的规则，才能启用自动转发。'));
    d.action('保存规则',() => {
      if (!form.reportValidity()) return;
      const rule = {...Object.fromEntries(new FormData(form)),id:r.id || '',rev:r.rev || 0,
        enabled:enabled.checked,image_ocr:ocr.checked,gpt_images:model.value==='qwen' && ocr.checked && fallback.checked,
        outbound_model:outModel.value,context_enabled:ctxOn.checked,preferences_enabled:prefOn.checked,
        sources:from(),targets:to(),kinds:lane.value==='art'?['image']:types()};
      if (!rule.sources.length || !rule.targets.length) throw new Error('请勾选来源群和目标群。');
      if (rule.lane==='art' && !imagesAllowed(data,rule.sources)) throw new Error('请先为所选来源群授权模型筛选及图片外发。');
      if (rule.sources.some(id => rule.targets.includes(id))) throw new Error('来源群和目标群不能重叠。');
      for (const [,,key] of lists) rule[key] = rule[key].split(/[,，\n]/).map(v => v.trim()).filter(Boolean);
      for (const key of ['threshold','intake_threshold','max_auto_age_hours','repeats','delay','hourly']) {
        if (rule[key]!=='' && rule[key]!=null) rule[key] = Number(rule[key]);
      }
      return data.act('rule',{rule,confirmed:true},d);
    },primary);
  }
  const imagesAllowed = (data,ids) => ids.every(id => data.sources.some(s => s.gid===id && s.models && s.images));
  const decisionLabels = {
    skipped:'已跳过', queued:'已入队', prefiltered:'本地预筛跳过', qwen_error:'Qwen 出错', gpt_error:'GPT 出错'
  };
  function decisionRow(data,item,latest=false) {
    const {status,model,score,threshold} = item;
    const title = latest ? '最近筛选' : item.rule;
    const result = badge(decisionLabels[status] || status,status==='queued',status!=='queued');
    const info = [stamp(item.at),groupName(data,item.gid),'本批 '+item.count+' 条'];
    if (model && !status.endsWith('_error')) info.push(models[model]);
    info.push(item.code==='legacy'?'评分未记录':score==null?'未评分':score+' 分');
    if (threshold!=null) info.push('当时门槛 '+threshold+' 分');
    const heading = actions(result,node('strong',title));
    if (!latest) heading.append(note(lanes[item.lane]));
    return box('relay-decision',heading,node('p',item.reason),note(info.join(' · ')));
  }
  function decisionHistory(data,id='') {
    const d = modal('筛选记录'), rows = data.decisions || [];
    const rules = new Map(data.rules.map(r => [r.id,r.name]));
    for (const row of rows) {
      if (!rules.has(row.rule_id)) rules.set(row.rule_id,row.rule);
    }
    const filter = select(d.body,'按规则查看','rule',[['','全部规则'],...rules],id);
    const list = box('relay-history'), summary = note('');
    summary.setAttribute('role','status');
    d.body.append(summary,list);
    function update() {
      const matches = rows.filter(item => !filter.value || item.rule_id===filter.value);
      summary.textContent = '显示 '+matches.length+' 批 · 仅查最近 100 批正式筛选（北京时间）。实际发送结果见「投递记录」。';
      list.replaceChildren(...matches.map(item => decisionRow(data,item)));
      if (!matches.length) empty(list,'暂无正式筛选记录。启用规则后等待新素材，试运行和盲测不计入这里。');
    }
    filter.onchange = update;
    update();
  }
  function rules(data) {
    const panel = card('');
    panel.append(head('转发规则',button('新建规则',() => ruleEditor(data),primary)),
      note(available(data)?'试运行会调用选定模型，结果标记为试运行，不会投递。':'尚未选定模型。试运行只检查本地条件，不判断笑点、不评分、不投递。'));
    const names = ids => ids.map(id => groupName(data,id)).join('、');
    for (const r of data.rules) {
      const ref = {id:r.id,rev:r.rev};
      const desc = box('',actions(node('h3',r.name),badge(lanes[r.lane || 'fun']),badge(r.enabled?'已开启':'已关闭',r.enabled)),
        note(names(r.sources)+' → '+names(r.targets)),
        note(models[r.model]+' · 图片 OCR '+(r.image_ocr===false?'关闭':'开启')+' · '+r.threshold+' 分起 · 延迟 '+r.delay+' 秒 · 每小时最多 '+r.hourly+' 批'));
      const run = button('试运行',() => data.act('trial',ref));
      const toggle = button(r.enabled?'停用':'启用',() => confirmAction(r.enabled?'停用规则':'启用自动转发',
        lanes[r.lane || 'fun']+' · '+r.name+' · '+names(r.sources)+' → '+names(r.targets),r.enabled?'确认停用':'确认启用',
        d => data.act('rule',{rule:{...r,enabled:!r.enabled},confirmed:true},d)),{
          disabled:!r.enabled && (!available(data) || r.model!==data.blind.model || (r.lane==='art' && !imagesAllowed(data,r.sources)))
        });
      const latest = data.decisions?.find(item => item.rule_id===r.id);
      const recent = latest ? decisionRow(data,latest,true) : note(r.enabled?
        '近期暂无正式筛选记录，等待符合条件的新素材。':'近期暂无正式筛选记录，启用后才会自动筛选。');
      panel.append(box('relay-row',desc,actions(run,button('编辑',() => ruleEditor(data,r)),toggle,
        button('删除',() => confirmAction('删除规则','删除「'+r.name+'」？','确认删除',
          d => data.act('remove',{...ref,confirmed:true},d),dangerous),dangerous)),
        box('relay-latest',recent,button('筛选记录',() => decisionHistory(data,r.id)))));
    }
    if (!data.rules.length) empty(panel,'还没有规则。同一来源可分别新建搞笑精选和瑟图规则，为两类内容各自勾选目标群。');
    return panel;
  }

  function picks(data) {
    const tabs = box('relay-lanes'), list = box('relay-stack');
    tabs.role = 'tablist';
    tabs.setAttribute('aria-label','精选分类');
    list.role = 'tabpanel';
    list.id = 'relay-picks';
    const outcome = {queued:'正式精选 · 已排队',trial:'试运行 · 未投递',skipped:'已跳过 · 未投递'};
    function choose(lane) {
      for (const tab of tabs.children) {
        const active = tab.dataset.lane===lane;
        tab.setAttribute('aria-selected',String(active));
        tab.tabIndex = active ? 0 : -1;
      }
      list.setAttribute('aria-labelledby','picks-'+lane);
      list.replaceChildren();
      for (const pick of data.picks) {
        if ((pick.lane || 'fun')!==lane || pick.items.length!==1 || !supported(pick.items[0])) continue;
        const material = pick.items[0];
        if (lane==='art' && material.kind!=='image') continue;
        const item = card('');
        item.classList.add('relay-stack');
        const rule = data.rules.find(r => r.id===pick.rule);
        item.append(head(rule?.name || pick.rule || lanes[lane],badge(outcome[pick.status] || statuses[pick.status] || pick.status,pick.status==='queued')),
          actions(badge(pick.category || kinds[material.kind]),note(stamp(pick.at)+' · '+(pick.score==null?'未评分':pick.score+' 分'))),
          node('p',pick.reason),content(material));
        const controls = actions();
        if (['trial','picked','queued'].includes(pick.status)) controls.append(button('预览发送',() => preview(data,material,pick),
          {disabled:!pick.id || !canSend(data,pick.items)}));
        controls.append(button('排除素材',() => data.act('exclude',{ids:pick.ids,excluded:true})));
        item.append(controls);
        list.append(item);
      }
      if (!list.childElementCount) empty(list,lane==='art'?artScope:'暂无搞笑精选。可用暂存素材试运行，或启用规则后等待新素材。');
    }
    for (const [key,label] of Object.entries(lanes)) {
      const tab = node('button',label);
      tab.type = 'button';
      tab.role = 'tab';
      tab.dataset.lane = key;
      tab.id = 'picks-'+key;
      tab.setAttribute('aria-controls',list.id);
      tab.onclick = () => choose(key);
      tab.onkeydown = e => {
        if (e.key!=='ArrowLeft' && e.key!=='ArrowRight') return;
        e.preventDefault();
        const next = tab.nextElementSibling || tab.previousElementSibling;
        next.click();
        next.focus();
      };
      tabs.append(tab);
    }
    choose('fun');
    return box('relay-stack',head('AI 精选',more('rules','管理规则')),
      note('两类内容分别设置目标群。试运行和已跳过的素材不会自动投递。'),
      box('relay-head',button('筛选记录与跳过原因',() => decisionHistory(data)),
        more('deliveries','查看投递结果')),tabs,list,jobs(data));
  }
  function compare(data,round) {
    const panel = card('');
    panel.classList.add('relay-stack');
    const columns = box('relay-columns');
    for (const key of ['a','b']) {
      const panel = box('relay-option',node('h3','方案 '+key.toUpperCase()));
      if (round[key].category && round[key].items.length) panel.append(badge(round[key].category==='插画'?'瑟图 · 插画':round[key].category));
      for (const item of round[key].items) panel.append(content(item));
      if (!round[key].items.length) panel.append(note('未选中素材'));
      columns.append(panel);
    }
    const all = node('details');
    all.append(node('summary','本轮全部候选 · '+round.items.length+' 条'),...round.items.map(item => content(item)));
    const votes = actions();
    for (const [vote,text] of [['a','选 A'],['b','选 B'],['both','都好'],['neither','都不好']]) {
      votes.append(button(text,async () => {
        votes.inert = true;
        try { await data.act('vote',{id:round.id,vote}); }
        finally { votes.inert = false; }
      }));
    }
    panel.append(node('h2','第 '+(data.blind.voted+1)+' 组'));
    if (round.images_omitted) panel.append(note('本组只比较文字，图片未发送给模型。'));
    if (!round.a.items.length && !round.b.items.length) {
      all.open = true;
      panel.append(node('strong','双方均跳过本组全部素材。请查看候选，判断是否赞同两边的取舍。'));
    }
    panel.append(columns,all,votes);
    return panel;
  }
  function results(data) {
    const report = data.blind.results;
    const panel = card('盲测结果');
    panel.append(note('都好 '+report.both+' 组 · 都不好 '+report.neither+' 组 · 两者选择一致 '+report.same+' 组'));
    const columns = box('relay-columns');
    for (const [model,title] of Object.entries(models)) {
      const m = report[model];
      const option = box('relay-option',head(title,badge('胜出 '+m.wins+' 组',true)),
        note('平均耗时 '+m.ms+' ms · P95 '+m.p95+' ms'),
        note('调用 '+m.calls+' 次 · 错误 '+m.errors+' 次 · '+(m.tokens==null?'Token 用量未返回':m.tokens+' tokens')),
        note('预计每天请求 '+m.daily+' 次'));
      const chosen = model===data.blind.model;
      option.append(button(chosen?'已选 '+title:'选择 '+title,() => confirmAction('选择正式模型',
        '将 '+title+' 用于素材筛选。自动发送仍需单独启用规则。','确认选择',
        d => data.act('select_model',{model,confirmed:true},d)),{disabled:chosen,primary:!chosen}));
      columns.append(option);
    }
    panel.append(columns);
    if (report.examples?.length) {
      const details = node('details');
      details.append(node('summary','复盘分歧与双差样本 · '+report.examples.length+' 组'));
      for (const example of report.examples) {
        const verdict = {qwen:'选择 Qwen',gpt:'选择 GPT',neither:'都不好',both:'都好'};
        const pair = box('relay-columns');
        for (const [key,title] of Object.entries(models)) {
          const pick = example[key];
          const option = box('relay-option',node('h3',title));
          if (pick.category) option.append(badge(pick.category));
          if (pick.reason) option.append(note(pick.reason));
          if (!pick.items.length) option.append(note('暂无可展示的素材'));
          for (const item of pick.items) option.append(content(item));
          pair.append(option);
        }
        details.append(note('当时投票 · '+verdict[example.vote]),pair);
      }
      panel.append(details);
    }
    return panel;
  }
  const historySources = data => data.sources.filter(s => s.enabled && s.models);
  function sampleHistory(data) {
    const d = modal('使用已有素材盲测');
    const group = select(d.body,'选一个来源群','source',
      historySources(data).map(s => [s.gid,groupLabel(data,s.gid)]),data.blind.history_source);
    d.body.append(note('保留已投票和已生成的组。后续只将选定群的暂存和新增素材（含手动补拉）提交给 Qwen 和 GPT。历史素材不会自动投递。'),
      note(modelScope));
    d.action('确认取样',() => data.act('blind_start',{history_source:group.value,confirmed:true},d),primary);
  }
  function blindPanel(data) {
    const {blind,probe} = data;
    const {pool,history_source:gid,running,current,results} = blind;
    const sources = historySources(data);
    const authorized = gid ? sources.some(s => s.gid===gid) : sources.length>0;
    const scope = gid ? groupLabel(data,gid)+' 的暂存和新消息（含手动补拉）' : '所有已授权来源群的新消息';
    const panel = card('');
    panel.classList.add('relay-stack');
    const state = available(data)?'已选 '+models[blind.model]:results?'待选模型':current?'请投票':running?'盲测中':blind.ready?'已暂停':'未开始';
    panel.append(head('Qwen 与 GPT',badge(state,available(data))),progress(blind));
    if (results) {
      panel.append(note(blind.report || '盲测已完成。'),note('选择或更换模型会停用自动规则并取消待发消息。'));
    } else {
      panel.append(node('strong','取样范围 · '+scope));
      if (pool) {
        panel.append(note('范围内可筛选 '+pool.available+' 条 · 等待重试 '+pool.waiting+' 条 · 范围外未用历史 '+pool.history+' 条'));
        if (pool.settling) panel.append(note('另有 '+pool.settling+' 条新素材未满 30 秒，稍后可筛选。'));
      }
      if (blind.report) panel.append(note(blind.report));
      if (current) panel.append(node('strong','请在下方投票。更改取样范围不影响本组。'));
      const tools = actions();
      if (blind.ready<blind.total) {
        if (!authorized) {
          panel.append(note('请先在「来源群」开启采集并授权模型筛选。'));
        } else if (running) {
          if (blind.retry_at) panel.append(note('系统将在 '+stamp(blind.retry_at)+'（北京时间）起自动重试。'));
          if (pool && !pool.available && !pool.waiting && !pool.settling && !blind.retry_at) {
            panel.append(note('当前范围暂无可用素材。等待新消息，或'+(gid?'在「来源群」补拉本群历史。':'从暂存库取样。')));
          }
        } else {
          tools.append(button(blind.ready || gid?'继续对比':'开始对比',
            () => confirmAction('启动盲测','将'+scope+'中的授权素材提交给 Qwen 和 GPT。保留已投票，期间不投递消息。',
              '确认开始',d => data.act('blind_start',gid?{history_source:gid,confirmed:true}:{},d)),primary));
        }
      }
      if (sources.length) tools.append(button('从暂存库取样',() => sampleHistory(data)));
      if (blind.ready<blind.total) tools.append(more('sources','管理来源群与补拉历史'));
      if (tools.childElementCount) panel.append(tools);
      if (running) panel.append(note('每 5 秒自动更新进度，盲测期间不投递消息。'));
      panel.append(note('比较同组素材的两份匿名精选，完成 '+blind.total+' 组投票后可选择正式模型。'),
        note('请比较选材和分类。截图看上下文是否完整，插画看画面质量。两份都不合适时，选「都不好」。'),note(standard));
    }
    panel.append(note(modelScope),box('relay-head',note(probe.detail || '尚未探测模型能力'),
      button('重新探测',() => data.act('probe',{}))));
    if (probe.available) panel.append(note(probe.vision?'Qwen 支持图片':'Qwen 仅支持文字'));
    return panel;
  }
  function blind(data) {
    const {blind} = data;
    const sections = box('relay-stack',blindPanel(data));
    if (blind.current) sections.append(compare(data,blind.current));
    if (blind.results) sections.append(results(data));
    sections.append(jobs(data));
    return sections;
  }

  async function reviewQueue(data) {
    const panel = card('');
    panel.classList.add('relay-stack');
    const summary = note('');
    summary.setAttribute('role','status');
    const list = box('relay-stack');
    const nav = box('relay-head');
    const pageSize = 20;
    async function load(offset) {
      const params = new URLSearchParams({offset:String(offset),limit:String(pageSize)});
      const res = await api('relay/review-queue?'+params);
      if (!live(data.token)) return;
      const rows = res.items || [];
      const total = res.total || 0;
      summary.textContent = '待审核候选共 '+total+' 项（按「素材 × 规则」独立展示与审批）';
      list.replaceChildren();
      for (const row of rows) {
        const item = row.item;
        const tMap = row.target_statuses || {};
        const tList = row.targets || [];
        const sentCount = Object.values(tMap).filter(v => v==='sent').length;
        const statusText = row.status==='partial_sent'
          ? '部分成功 · '+sentCount+' / '+Math.max(tList.length, Object.keys(tMap).length)
          : (queueLabels[row.status]||row.status||'待审阅');
        const cardRow = box('relay-item relay-stack');
        const meta = actions(
          badge(kinds[item.kind]),
          node('strong','规则：'+row.rule_name),
          badge(statusText, row.status==='sent', ['partial_sent','delivery_failed','delivery_uncertain','missing_context'].includes(row.status))
        );
        if (row.intake_score != null) meta.append(badge((models[row.intake_model]||row.intake_model||'初评')+' '+row.intake_score+'分'));
        cardRow.append(
          meta,
          note('来源群：'+groupName(data,row.gid)+'　目标群：'+(tList.map(t => row.target_names?.[t] || groupName(data,t)).join('、') || '未配置')),
          content(item)
        );
        if (row.intake_reason) cardRow.append(note('初评理由：'+row.intake_reason));
        if (row.skip_reason) cardRow.append(note('状态说明：'+row.skip_reason));
        if (Object.keys(tMap).length) {
          const perTargetBox = box('relay-stack');
          for (const [tid, tst] of Object.entries(tMap)) {
            const tRow = actions(
              node('span', row.target_names?.[tid] || groupName(data,tid)),
              badge(queueLabels[tst]||tst, tst==='sent', ['delivery_failed','delivery_uncertain'].includes(tst))
            );
            if (tst === 'delivery_failed') {
              tRow.append(button('仅重试此群', async () => {
                if (!row.delivery_job_id) {
                  U.notice('未找到对应的投递任务，请刷新待审核页后重试。', true);
                  return;
                }
                await data.act('queue_action',{id:row.delivery_job_id,op:'retry',target:tid});
              }));
            }
            perTargetBox.append(tRow);
          }
          cardRow.append(perTargetBox);
        }
        cardRow.append(actions(
          button('批准发送',() => confirmAction(
            '批准发送至指定规则',
            '规则「'+row.rule_name+'」→ 目标群：'+(tList.map(t => row.target_names?.[t] || t).join('、') || '无')+'。确认加入发送队列？',
            '确认批准',
            d => data.act('manual_decision',{
              item_id:row.item_id,
              rule_id:row.rule_id,
              rule_rev:row.rule_rev,
              candidate_version:row.candidate_version,
              targets:tList,
              decision:'approve_send'
            },d)
          ),primary,{disabled:!row.rule_enabled || !tList.length}),
          button('仅喜欢',() => data.act('feedback',{item_id:row.item_id,signal:'like'})),
          button('预览发送',() => preview(data,item),{disabled:!canSend(data,[item])}),
          button('重新评分',() => rescoreDialog(data,item)),
          button('拒绝本规则',() => data.act('manual_decision',{item_id:row.item_id,rule_id:row.rule_id,decision:'reject'}),dangerous),
          button('全局排除',() => confirmAction('全局排除素材','这将排除该素材在全部规则下的候选并取消所有待发送记录，确认继续？','确认全局排除',d => data.act('manual_decision',{item_id:row.item_id,decision:'exclude_global'},d),dangerous),dangerous)
        ));
        list.append(cardRow);
      }
      if (!rows.length) empty(list,'当前没有待人工审核的候选。');
      nav.replaceChildren(
        button('上一页',() => load(Math.max(0,offset-pageSize)),{disabled:!offset}),
        note('第 '+(Math.floor(offset/pageSize)+1)+' 页 · 共 '+total+' 项'),
        button('下一页',() => load(offset+pageSize),{disabled:offset+pageSize>=total})
      );
      data.reload = () => load(offset);
    }
    panel.append(head('待审核队列',more('library','打开素材库')),note('每张卡片严格绑定一条转发规则及其目标群，禁止跨规则自动猜测审批目标。'),summary,list,nav);
    await load(0);
    return panel;
  }

  function modelsPanel(data) {
    const v2 = data.v2 || {}, quota = data.quota || {}, gptQ = quota.gpt || {}, qwenQ = quota.qwen || {};
    const panel = card('');
    const form = node('form',undefined,'relay-stack');
    form.onsubmit = e => e.preventDefault();
    const enabled = check(form,'启用 V2 双阶段智能筛选流水线（关闭则保持 V1 兼容模式）',!!v2.enabled);
    const inSec = box('relay-fields');
    form.append(inSec);
    const inModel = select(inSec,'入库模型','intake_model',Object.entries(intakeModels),v2.intake_model || 'qwen');
    const inPrev = field(inSec,'入库图片预览上限','intake_preview_limit',v2.intake_preview_limit ?? 5,'number');
    inPrev.min = 1; inPrev.max = 5;
    const inBatchRow = box('relay-fields');
    form.append(inBatchRow);
    const inBatch = field(inBatchRow,'入库单批素材数量','intake_batch_size',v2.intake_batch_size ?? 4,'number');
    inBatch.min = 1; inBatch.max = 4;

    const outSec = box('relay-fields');
    form.append(outSec);
    const outModel = select(outSec,'默认出库模型','default_outbound_model',Object.entries(outboundModels),v2.default_outbound_model || 'gpt');
    const effort = select(outSec,'GPT 推理强度','gpt_reasoning_effort',[['low','Low'],['medium','Medium'],['high','High']],v2.gpt_reasoning_effort || 'medium');
    const outPrevRow = box('relay-fields');
    form.append(outPrevRow);
    const outPrev = field(outPrevRow,'出库图片预览上限','outbound_preview_limit',v2.outbound_preview_limit ?? 5,'number');
    outPrev.min = 1; outPrev.max = 5;

    const limSec = box('relay-fields');
    form.append(limSec);
    const dailyLim = field(limSec,'GPT 每日请求上限（北京时间）','gpt_daily_limit',v2.gpt_daily_limit ?? 30,'number');
    dailyLim.min = 0; dailyLim.max = 1000;
    const hourlyLim = field(limSec,'GPT 每小时请求上限','gpt_hourly_limit',v2.gpt_hourly_limit ?? 6,'number');
    hourlyLim.min = 0; hourlyLim.max = 100;
    const maxAgeRow = box('relay-fields');
    form.append(maxAgeRow);
    const maxAge = field(maxAgeRow,'自动投递最大素材年龄（小时）','max_auto_age_hours',v2.max_auto_age_hours ?? 6,'number');
    maxAge.min = 1; maxAge.max = 72;

    const indep = check(form,'独立复评，隐藏初评分数和理由',v2.independent_review ?? true);
    const usePref = check(form,'允许使用主人审美偏好（最多 2 正 2 负样例）',v2.use_preferences ?? true);
    const fallback = check(form,'模型不可用时自动降级（默认关闭）',!!v2.auto_fallback);

    const srcOverride = box('relay-stack');
    const ovSelects = {};
    if (data.sources.length) {
      srcOverride.append(node('strong','来源群入库模型覆盖'));
      for (const s of data.sources) {
        ovSelects[s.gid] = select(srcOverride,groupLabel(data,s.gid),'ov_'+s.gid,[['','跟随全局'],...Object.entries(intakeModels)],(v2.source_intake_models||{})[s.gid]||'');
      }
    }

    form.append(srcOverride,actions(
      button('测试模型连接',() => data.act('probe',{})),
      button(v2.paused?'恢复评分':'暂停评分',() => data.act('pause_scoring',{paused:!v2.paused})),
      button('保存设置',() => confirmAction('保存模型与额度设置','保存后配置版本将更新，在途旧任务会在提交前重新校验。','确认保存',d => {
        const ov = {};
        for (const [g,sel] of Object.entries(ovSelects)) if (sel.value) ov[g] = sel.value;
        return data.act('v2_settings',{
          confirmed:true,
          settings:{
            enabled:enabled.checked,
            intake_model:inModel.value,
            intake_preview_limit:Number(inPrev.value),
            intake_batch_size:Number(inBatch.value),
            default_outbound_model:outModel.value,
            gpt_reasoning_effort:effort.value,
            outbound_preview_limit:Number(outPrev.value),
            gpt_daily_limit:Number(dailyLim.value),
            gpt_hourly_limit:Number(hourlyLim.value),
            max_auto_age_hours:Number(maxAge.value),
            independent_review:indep.checked,
            use_preferences:usePref.checked,
            auto_fallback:fallback.checked,
            source_intake_models:ov
          }
        },d);
      }),primary)
    ));
    const usageCard = card('');
    usageCard.classList.add('relay-stack');
    usageCard.append(head('今日额度与遥测（北京时间 '+(quota.day||'—')+'）',badge(v2.paused?'评分已暂停':'配置 v'+(v2.config_version||1),!v2.paused)));
    const rows = box('relay-funnel');
    for (const [label,val] of [
      ['今日 GPT 请求',(gptQ.requests||0)+' / '+(gptQ.daily_limit??30)],
      ['本小时 GPT 请求',(gptQ.hourly_requests||0)+' / '+(gptQ.hourly_limit??6)],
      ['GPT 输入/输出 Token',(gptQ.input_tokens||0)+' / '+(gptQ.output_tokens||0)],
      ['GPT 平均耗时',(gptQ.avg_ms||0)+' ms'],
      ['GPT 失败次数',gptQ.failures||0],
      ['今日 Qwen 请求',qwenQ.requests||0],
      ['缓存命中',quota.total_cache_hits||0],
      ['等待复评积压',quota.pending_outbound||0]
    ]) rows.append(box('relay-funnel-cell',node('span',label,'relay-note'),node('strong',String(val))));
    usageCard.append(rows);
    if (gptQ.recover_at) usageCard.append(note('达到额度上限，预计恢复时间（北京时间）：'+stamp(gptQ.recover_at)));
    usageCard.append(note('账号真实剩余额度不可由本地获取，不展示虚构百分比。'));
    panel.classList.add('relay-stack');
    panel.append(head('模型与额度'),form);
    return box('relay-stack',usageCard,panel);
  }

  function preferencesPanel(data) {
    const prefs = data.preferences || {};
    const panel = card('');
    panel.classList.add('relay-stack');
    panel.append(head('审美偏好与反馈统计'),note('仅通过历史反馈统计与相似正反例检索辅助评分，不额外调用 GPT，原图到期后自动清理正文仅保留匿名统计。'));
    const t = prefs.totals || {};
    const grid = box('relay-funnel');
    for (const [label,val] of [
      ['喜欢 / 顶级好屎',(t.positive||0)+' / '+(t.top_tier||0)],
      ['不喜欢',t.negative||0],['人工评分条数',t.manual_scored||0],
      ['分类纠错',t.wrong_category||0],
      ['入库平均误差',prefs.intake_mae==null?'—':prefs.intake_mae],
      ['出库平均误差',prefs.outbound_mae==null?'—':prefs.outbound_mae]
    ]) grid.append(box('relay-funnel-cell',node('span',label,'relay-note'),node('strong',String(val))));
    panel.append(grid);
    if (prefs.by_category?.length) {
      const catCard = card('分类偏好比例');
      for (const c of prefs.by_category) {
        catCard.append(box('relay-row',box('',node('strong',c.category),note('喜欢 '+c.positive+' · 不喜欢 '+c.negative+(c.manual_avg!=null?' · 人工均分 '+c.manual_avg:''))),badge(c.like_rate==null?'暂无':c.like_rate+'%',c.like_rate>=60)));
      }
      panel.append(catCard);
    }
    if (prefs.recent?.length) {
      const rec = card('最近反馈');
      for (const r of prefs.recent.slice(0,20)) {
        rec.append(box('relay-row',box('',node('strong',signalLabels[r.signal]||r.signal),note([stamp(r.at),r.corrected_category||r.category,r.manual_score!=null?r.manual_score+' 分':'',r.note].filter(Boolean).join(' · '))),button('撤销',() => data.act('remove_feedback',{id:r.id}))));
      }
      panel.append(rec);
    }
    return panel;
  }

  function comparePanel(data) {
    const cmp = data.compare || {};
    const panel = card('');
    panel.classList.add('relay-stack');
    panel.append(head('模型对照（Qwen vs GPT）'),note('不会自动对所有低分素材调用 GPT。如需补评，请在素材库选择指定条目并确认预估请求次数。'));
    const grid = box('relay-funnel');
    for (const [label,val] of [
      ['配对素材数',cmp.paired_count||0],
      ['Qwen 平均分',cmp.qwen_avg==null?'—':cmp.qwen_avg],
      ['GPT 平均分',cmp.gpt_avg==null?'—':cmp.gpt_avg],
      ['Qwen 人工一致率',cmp.qwen_agreement==null?'—':cmp.qwen_agreement+'%'],
      ['GPT 人工一致率',cmp.gpt_agreement==null?'—':cmp.gpt_agreement+'%']
    ]) grid.append(box('relay-funnel-cell',node('span',label,'relay-note'),node('strong',String(val))));
    panel.append(grid);
    const bins = cmp.diff_bins || {};
    const hist = box('relay-actions');
    for (const [k,v] of Object.entries(bins)) hist.append(badge('GPT-Qwen '+k+'：'+v));
    panel.append(node('strong','评分差值分布（GPT − Qwen）'),hist);
    for (const [title,list] of [['Qwen 高分 / GPT 低分',cmp.qwen_high_gpt_low||[]],['GPT 高分 / Qwen 低分',cmp.gpt_high_qwen_low||[]]]) {
      const sub = card(title);
      for (const e of list.slice(0,10)) {
        sub.append(box('relay-row',box('',node('strong',e.qwen_cat+' → '+e.gpt_cat),note('Qwen '+e.qwen_score+' 分（'+e.qwen_reason+'） · GPT '+e.gpt_score+' 分（'+e.gpt_reason+'）')),badge('差值 '+(e.diff>0?'+':'')+e.diff)));
      }
      if (!list.length) sub.append(note('暂无显著分歧样本。'));
      panel.append(sub);
    }
    if (cmp.category_mismatches?.length) {
      const errCard = card('常见分类差异');
      for (const c of cmp.category_mismatches) errCard.append(box('relay-row',node('strong',c.pair),badge(c.count+' 次')));
      panel.append(errCard);
    }
    return panel;
  }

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
    'waiting_delivery_quota', 'waiting_vision', 'missing_context', 'delivery_failed', 'cancelled'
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
    'delivery_uncertain', 'missing_context', 'intake_done', 'outbound_done', 'sent', 'cancelled'
  ];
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
      ...filterStatusOptions.map(st => [st, queueLabels[st] || st])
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
        ['JSON失败率', formatPct(metrics.invalid_json_rate)],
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
        chips.append(badge((queueLabels[st] || st) + ' ' + cnt, st === 'sent', ['model_unavailable', 'delivery_failed', 'delivery_uncertain', 'missing_context'].includes(st)));
      }
      summaryCard.replaceChildren(
        head('持久化处理队列', note('自动刷新间隔 5 秒')),
        note('移除 15 分钟回看窗口，服务重启后自动恢复租约并继续未完成任务。'),
        chips
      );

      // 7. Task list
      const items = q.items || [];
      const activeFilters = [
        gidSel.value ? groupName(data, gidSel.value) : '',
        statusSel.value ? (queueLabels[statusSel.value] || statusSel.value) : '',
        tierSel.value || ''
      ].filter(Boolean);
      listStatus.textContent = '当前显示 ' + items.length + ' 条任务' + (activeFilters.length ? '（筛选：' + activeFilters.join(' · ') + '）' : '');
      taskList.replaceChildren();
      for (const j of items) {
        const titleRow = actions(
          tierBadge(j.priority_tier),
          badge(queueLabels[j.status] || j.status, j.status === 'sent', ['model_unavailable', 'delivery_failed', 'delivery_uncertain', 'missing_context'].includes(j.status)),
          node('strong', j.skip_reason || j.error || '正常')
        );
        if (j.manual_boost) titleRow.append(badge('置顶', true));
        if (j.last_error_code) titleRow.append(badge(j.last_error_code, false, true));
        if (j.excluded) titleRow.append(badge('已排除', false, true));

        const infoParts = [
          stageLabels[j.stage] || j.stage,
          j.model ? (models[j.model] || j.model) : '',
          groupName(data, j.gid),
          j.source_kind || '',
          '尝试 ' + (j.attempts ?? 0) + '/' + (j.max_attempts ?? 0),
          j.updated_at ? stamp(j.updated_at) : ''
        ].filter(Boolean);
        if (j.next_attempt_at && Number(j.next_attempt_at) > Date.now() / 1000) {
          infoParts.push('下次重试 ' + stamp(j.next_attempt_at));
        }

        const body = box('relay-stack relay-task-body', titleRow, note(infoParts.join(' · ')));
        const btns = actions();
        if (waitingStatuses.includes(j.status)) {
          btns.append(button('优先处理', () => queueControl('prioritize_job', j.id)));
        }
        if (retryableStatuses.includes(j.status)) {
          btns.append(button('重试', () => data.act('queue_action', {id: j.id, op: 'retry'})));
        }
        if (waitingStatuses.includes(j.status)) {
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

  async function render(target,page,token) {
    const label = (pages.find(([key]) => key===page) || pages[0])[1];
    U.heading('搬屎中心','跨群转发 · '+label,button('刷新状态',U.render));
    const data = await api('relay');
    if (!live(token)) return;
    data.token = token;
    data.post = (action,params) => api('relay/'+action,{...params,operation_id:crypto.randomUUID()});
    data.act = async (action,params,d) => {
      data.pending = true;
      let result;
      try { result = await data.post(action,params); }
      finally { data.pending = false; }
      if (!live(token)) return;
      if (d) d.element.close();
      showMessage('workspace-error','');
      U.notice(result.message);
      await (data.reload || U.render)();
    };
    const renderPage = new Map([
      ['',overview],['sources',sources],['library',library],['review',reviewQueue],
      ['rules',rules],['models',modelsPanel],['preferences',preferencesPanel],
      ['compare',comparePanel],['queue',queuePanel],
      ['picks',picks],['blind',blind],['deliveries',deliveries]
    ]);
    const content = await (renderPage.get(page) || overview)(data);
    if (!live(token)) return;
    const root = box('relay',content);
    target.replaceChildren(root);
    if (page==='blind' || page==='deliveries' || page==='queue') watch(data,page,root);
  }
  function watch(data,page,root) {
    const canPoll = () => live(data.token) && !data.pending && !document.hidden && !document.querySelector('dialog[open]');
    function schedule() {
      const needed = page==='queue'
        ? true
        : page==='blind'
          ? data.blind.running || data.jobs.some(j => ['queued','running'].includes(j.status))
          : data.deliveries.some(d => ['pending','sending'].includes(d.status));
      if (!live(data.token) || !needed) return;
      const timer = setTimeout(async () => {
        U.state.timers.delete(timer);
        if (!canPoll()) return schedule();
        try {
          if (page==='queue') {
            if (data.refreshQueue) await data.refreshQueue();
            if (live(data.token)) schedule();
            return;
          }
          const next = await api('relay');
          if (!canPoll()) return schedule();
          if (page==='blind' && !data.blind.results && !next.blind.results &&
              data.blind.current?.id===next.blind.current?.id && data.blind.voted===next.blind.voted) {
            Object.assign(data,next);
            const sections = root.firstElementChild;
            const panel = blindPanel(data), tasks = jobs(data);
            if (!sections.firstElementChild.isEqualNode(panel)) sections.firstElementChild.replaceWith(panel);
            if (!sections.lastElementChild.isEqualNode(tasks)) sections.lastElementChild.replaceWith(tasks);
          } else {
            Object.assign(data,next);
            root.replaceChildren(page==='blind'?blind(data):deliveries(data));
          }
          schedule();
        } catch (e) {
          if (live(data.token)) U.notice('自动刷新已停止。'+e.message,true);
        }
      },5000);
      U.state.timers.add(timer);
    }
    schedule();
  }
  return {render,pages,href};
})();
