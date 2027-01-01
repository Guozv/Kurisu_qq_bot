import {
  actions, allCats, available, badge, box, button, confirmAction, field, groupLabel, categoryLabel, reviewLabels, lanes, modal, models,
  multi, node, note, primary, queueLabels, select, stamp, supported, targets
} from './shared.js';

function thumbnail(gid, id) {
  const img = node('img');
  img.alt = '素材图片';
  img.loading = 'lazy';
  img.src = '/api/workspace/relay/image/' + encodeURIComponent(gid) + '/' + encodeURIComponent(id);
  img.onerror = () => img.replaceWith(note('图片已失效'));
  return img;
}
function photo(gid, id) {
  const img = thumbnail(gid,id);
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
const correctionCategories = {...lanes,reaction:'纯表情'};
const correctionActions = {
  fun:'不是纯表情，改为屎', art:'不是纯表情，改为涩图', reaction:'是纯表情，归档'
};
const checks = {
  standalone: 'Qwen 独立复核 · 有独立内容',
  confirmed:'Qwen 独立复核 · 两次均判为纯表情',
  disputed:'Qwen 独立复核 · 两次判断不一致，待核',
  unavailable:'Qwen 独立复核未完成，待核',
  '':'未进行额外复核'
};
const corrected = item => !!(item.correction || item.reaction_corrected);
function reactionInfo(parent,rating) {
  if (rating?.is_reaction===true) parent.append(' ',badge('纯反应表情',false,true));
  if (rating?.reaction_check!=null && Object.hasOwn(checks,rating.reaction_check)) {
    parent.append(note(checks[rating.reaction_check]));
  }
}
function correctionButtons(data,item,detail) {
  const panel = actions();
  panel.setAttribute('role','group');
  panel.setAttribute('aria-label','纠正表情识别');
  for (const [decision,title] of Object.entries(correctionActions)) {
    // A retry from this detail view must reuse the receipt if the first response was lost.
    const operationId = crypto.randomUUID();
    panel.append(button(title,() => confirmAction(
      '确认「'+title+'」？',
      '仅在管理页纠正，保留原评分，取消未开始发送的待发任务。已发消息不会撤回，纠正后不自动补发。素材仅供审阅，不能直接发送。',
      '确认纠正',async d => {
        if (data.pending || !detail.element.open || data.writable===false) return;
        await data.act('correct_reaction',{item_id:item.id,decision,confirmed:true},d,operationId);
        detail.element.close();
      }
    ),{disabled:item.correction===decision || data.writable===false}));
  }
  return panel;
}

function deliveryHint(item) {
  if (corrected(item)) return '';
  if (item.delivery_mode==='images_only') return '仅发全部原图，不含聊天文字。';
  if (item.kind==='forward') return '匿名整包发送，保留聊天和图片。';
  return item.context_required?'附带匿名关联讨论。':'';
}
function content(item,anonymous=false) {
  const body = box('relay-content');
  if (corrected(item)) {
    const who = item.correction?'主人纠正 · '+correctionCategories[item.correction]:'主人已纠正';
    body.append(node('strong',who+' · 仅供审阅'));
  }
  const hint = item.delivery_mode && deliveryHint(item);
  if (hint) body.append(note(hint));
  if (item.context_required && !item.context) body.append(note('关联讨论已失效，这张截图不能单独发送。'));
  contextBlock(body,'截图前',item.context?.before);
  const speakers = new Map();
  for (const part of item.nodes) {
    const row = box('relay-part');
    if (anonymous && part.speaker) row.append(note(part.speaker));
    else if (!anonymous && item.kind === 'forward') {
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

function category(item,fallback) {
  return item.display_category ?? categoryLabel(item.intake?.category || item.review?.category || fallback || item.outbound?.category);
}
function reviewState(item) {
  if (item.queue?.status==='review_pending') return 'pending';
  if (item.review_status) return item.review_status;
  if (item.queue?.status==='skipped') return 'skipped';
  if (item.review_status==null && [item.intake?.category,item.review?.category,item.outbound?.category].includes('写真待核')) return 'pending';
  return '';
}
function reviewReason(item) {
  return item.review_reason || item.outbound?.reason || item.queue?.skip_reason || item.intake?.reason;
}
function canSend(data,items,pick) {
  return available(data) && items.length===1 && !corrected(items[0]) && !reviewState(items[0]) && !pick?.review_status &&
    (!(items[0].context_required || pick?.context_required || pick?.category==='上下文截图') || !!items[0].context) && supported(items[0]) && !items[0].excluded && !items[0].archived && !items[0].incomplete &&
    data.sources.some(s => s.enabled && s.gid===items[0].gid);
}
function preview(data,item,pick) {
  const d = modal('选择目标群');
  const heading = pick ? lanes[pick.lane || 'fun'] : '素材库 · '+(category(item)||'未分类');
  d.body.append(node('strong',heading));
  const dest = multi(d.body,'已加入且已授权的目标群（最多 10 个）',targets(data).filter(([id]) => id!==item.gid));
  d.body.append(note('这是手动发送，请自行核对内容和目标群。'),note(deliveryHint(item)+'请检查图内昵称和水印。'));
  d.action('生成预览',async () => {
    const groups = dest();
    if (!groups.length || groups.length>10) throw new Error('请选择 1 至 10 个目标群。');
    const body = {ids:[item.id],targets:groups};
    if (pick) body.pick_id = pick.id;
    const result = await data.post('preview',body);
    if (!d.element.open) return;
    if (result.items.length!==1) throw new Error('一次只能发送一件素材，请重新选择。');
    if (corrected(result.items[0])) throw new Error('主人已纠正，素材仅供审阅。');
    const state = reviewState(result.items[0]);
    if (state) throw new Error('素材'+reviewLabels[state]+'，不能发送。');
    const context = result.items[0].context;
    if ((item.context_required || result.items[0].context_required || pick?.context_required || pick?.category==='上下文截图' || item.context) &&
        ![...(context?.before || []),...(context?.after || [])].some(row => row.text?.trim())) {
      throw new Error('缺少关联讨论，这张截图不能单独发送。');
    }
    d.element.querySelector('h2').textContent = '核对匿名内容';
    d.body.replaceChildren(node('strong',heading+' → '+result.targets.map(id => groupLabel(data,id)).join('、')),
      note(result.message),content({...result.items[0],delivery_mode:result.delivery_mode ?? result.items[0].delivery_mode},true));
    d.footer.replaceChildren();
    d.action('确认发送',() => data.act('send',{token:result.token,confirmed:true},d),primary);
  },primary);
}
function reviewLine(item) {
  const review = item.review;
  const scored = review?.status==='scored' && Number.isFinite(review.score);
  const status = review?.status==='excluded' ? '已跳过评分' :
    review?.status==='unavailable' ? '评分不可用' : '未评分';
  const line = box('relay-review',scored ? node('strong',review.score+' 分') : badge(status));
  if (category(item)) line.append(node('span',category(item)));
  if (review) {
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
function samplingDetails(assessment) {
  const sample = assessment.samples;
  const hint = sample?.preflight ? '已按上下文预算精简输入 · ' : sample?.input_level ? 'HTTP 413 后已精简输入 · ' : '';
  if (hint && !sample.positions?.length) return note(hint + '无图片预览');
  if (!sample?.positions?.length) return note(assessment.views ? '预览 '+assessment.views+' 张，未记录原图序号' : '无图片预览');
  const extra = (sample.views || []).filter(v => v.kind!=='image')
    .map(v => '图 '+v.position+' 用了 '+v.count+(v.kind==='panels'?' 张切片':' 帧动图'));
  return note([hint+'共 '+sample.total+' 张原图，抽看第 '+sample.positions.join('、')+' 张',...extra,
    '合计 '+assessment.views+' 张预览'+(sample.max_side?' · 预览长边最多 '+sample.max_side+' px':'')].join(' · '));
}
function itemDetailModal(data, item) {
  const d = modal('素材评分详情');
  const meta = box('relay-stack');
  const state = reviewState(item);
  const pending = state==='pending';
  const reason = state && reviewReason(item);
  meta.append(correctionButtons(data,item,d));
  for (const p of item.compression||[]) {
    meta.append(note('第 '+p.index+' 张 · '+p.original_size.join(' × ')+' → '+p.size.join(' × ')+' px · '+
      (p.before/1048576).toFixed(2)+' → '+(p.after/1048576).toFixed(2)+' MiB · '+p.format+
      (p.frames>1?' · '+p.frames+' 帧':'')));
  }
  if (category(item) && !corrected(item)) meta.append(node('strong',category(item)));
  if (state) meta.append(actions(badge(reviewLabels[state],false,pending),note(reason||'')));
  if (item.intake) {
    meta.append(node('strong','入库初评 · '+(models[item.intake.model]||item.intake.model)+(item.intake.legacy?'（旧版）':'')),
      note(['初评 '+(item.intake.score??'—'),item.intake.origin==='manual'?'人工重评仅供审阅，不会自动投递':'','置信度 '+(item.intake.confidence??'—'),'提示词 '+item.intake.prompt_version].filter(Boolean).join(' · ')),
      note('描述：'+(item.intake.description||'—')),
      note((item.intake.share_score!=null ? '分享 '+item.intake.share_score :
        item.intake.humor_score!=null ? '旧版搞笑分 '+item.intake.humor_score : '分享 —')+
        ' / 审美 '+(item.intake.art_score??'—')+' / 质量 '+(item.intake.quality_score??'—')),
      samplingDetails(item.intake),
      note('理由：'+(item.intake.reason||item.intake.error||'—')));
    reactionInfo(meta,item.intake);
    if (item.intake.tags?.length) meta.append(note('内容描述 · '+item.intake.tags.join('、')));
  } else if (item.review) {
    meta.append(reviewLine(item));
    reactionInfo(meta,item.review);
  }
  if (item.outbound) {
    meta.append(node('strong','出库复评 · '+(models[item.outbound.model]||item.outbound.model)+(item.outbound.legacy?'（旧版）':'')),
      samplingDetails(item.outbound),
      note(pending ? '复评 —' : ['复评 '+(item.outbound.score??'—'),item.outbound.recommend?'推荐转发':'不推荐','置信度 '+(item.outbound.confidence??'—')].join(' · ')));
    reactionInfo(meta,item.outbound);
    if (!pending) meta.append(note('理由：'+(item.outbound.reason||item.outbound.error||'—')));
  } else if (pending) meta.append(note('复评 —'));
  if (item.queue && !(state && ['category_mismatch','review_pending','skipped'].includes(item.queue.status))) {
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
    if (m === 'qwen_intake' || m === 'compare') estNote.textContent += '如需核实表情用途，会再请求一次 Qwen。';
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

function fixCategoryDialog(data, item) {
  const d = modal('修正素材分类');
  const opts = allCats.map(c => [c,c]);
  const cat = select(d.body,'正确分类','category',opts,category(item));
  const reason = field(d.body,'备注（可选）','note','');
  reason.maxLength = 100;
  d.action('保存分类修正',() => data.act('feedback',{item_id:item.id,signal:'wrong_category',corrected_category:cat.value,note:reason.value.trim()},d),primary);
}

export {
  canSend, category, corrected, reactionInfo, reviewState, reviewReason, content, feedbackScoreDialog, fixCategoryDialog, itemDetailModal, preview,
  rescoreDialog, reviewLine, scoreBar, thumbnail
};
