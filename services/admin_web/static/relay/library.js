import {
  actions, allCats, api, autoReview, available, badge, box, button, card, check, confirmAction,
  dangerous, empty, field, groupLabel, groupName, head, intakeModels, kinds, lanes, live,
  modal, models, more, node, note, outboundModels, primary, queueLabels, reviewLabels, reviewPolicy,
  reviewScope, select, signalLabels, staging, stamp, status, supported, U
} from './shared.js';
import {
  canSend, corrected, category as categoryOf, reviewReason, reviewState, content, feedbackScoreDialog, fixCategoryDialog, itemDetailModal, preview,
  rescoreDialog, reviewLine, scoreBar
} from './materials.js';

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
  const ruleSel = select(form, '转发规则', 'rule_id', enabledRules.map(r => [r.id, r.name+'（'+lanes[r.lane || 'fun']+' ≥ '+r.threshold+'）']), enabledRules[0].id);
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
      const rule = enabledRules.find(r => r.id===res.rule_id) || enabledRules[0];
      curPreview = res;
      const sk = res.skipped || {};
      const skippedLine = [
        sk.already_sent ? '已发 '+sk.already_sent : '',
        sk.duplicate ? '重复 '+sk.duplicate : '',
        sk.below_threshold ? '未达标 '+sk.below_threshold : '',
        sk.category_mismatch ? '超出规则范围 '+sk.category_mismatch : '',
        sk.local_filter ? '本地过滤 '+sk.local_filter : '',
        sk.missing_context ? '缺上下文 '+sk.missing_context : '',
        sk.excluded_or_stopped ? '排除/停发 '+sk.excluded_or_stopped : '',
        sk.unscored ? '未评分 '+sk.unscored : '',
      ].filter(Boolean).join(' · ') || '无';
      previewBox.replaceChildren(
        node('strong', '可补发 '+res.count+' 条达标未发素材'),
        note('目标群：'+groupLabel(data, res.target)+' · 门槛：'+lanes[res.lane || 'fun']+' ≥ '+res.threshold+' 分'),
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
  const active = Object.values(data.catchup || {}).filter(j => j && (j.active || j.cancellable));
  if (!active.length) return [];
  return active.map(j => {
    const boxEl = card('');
    const headRow = actions(
      badge(j.active ? '补发中' : '补发待发送', true),
      node('strong', (j.rule_name || '规则') + ' → ' + groupName(data, j.target)),
      note('已入队 ' + (j.sent_count || 0) + ' / ' + (j.queued_total || 0) + ' 条（跳过 ' + (j.skipped_count || 0) + ' 条）'),
      button('停止补发', () => confirmAction('停止补发', '确认停止往群 ' + groupName(data, j.target) + ' 的补发队列？本批待发送消息会一并取消，已交给 QQ 的消息可能无法撤回。', '停止补发',
        d => data.act('catchup_cancel', {target: String(j.target), batch_id: j.batch_id, confirmed: true}, d), dangerous), {danger: true})
    );
    boxEl.append(headRow);
    if (j.last_message) boxEl.append(note(j.last_message));
    return boxEl;
  });
}

async function library(data) {
  const filters = card('');
  filters.classList.add('relay-stack');
  const controls = box('relay-filters');
  const gid = select(controls,'来源群','gid',[['','全部来源'],...data.sources.map(s => [s.gid,groupLabel(data,s.gid)])]);
  const kind = select(controls,'消息类型','kind',[['','全部类型'],...Object.entries(kinds)]);
  const category = select(controls,'评分分类','category',[['','全部分类'],...allCats.map(c => [c,c])]);
  const reviewStatus = select(controls,'复评状态','review_status',[['','全部复评状态'],...Object.entries(reviewLabels)]);
  const intakeOrigin = select(controls,'初评来源','intake_origin',[['','全部初评来源'],['manual','人工重评']]);
  const intakeModel = select(controls,'入库模型','intake_model',[['','全部'],['qwen','Qwen'],['gpt','GPT']]);
  const outboundModel = select(controls,'出库模型','outbound_model',[['','全部'],['gpt','GPT'],['qwen','Qwen'],['local','本地规则'],['manual','人工审核']]);
  const divFilter = select(controls,'状态/分歧','special',[
    ['','全部素材'],['high','评分分歧 ≥20'],['qwen_high','Qwen 高 / GPT 低'],['gpt_high','GPT 高 / Qwen 低'],
    ['sent','已发送'],['unsent','未发送'],['context','需要上下文'],['excluded','已人工排除'],
    ['failed','失败/异常'],['archived','已归档表情包']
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
    if (reviewStatus.value) params.set('review_status',reviewStatus.value);
    if (intakeOrigin.value) params.set('intake_origin',intakeOrigin.value);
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
    summary.textContent = (divFilter.value==='archived' ? '已归档表情包 ' : (data.v2?.enabled ? '已评分 ' : 'Qwen 已评分 '))+reviewed+' / '+total+' 条';
    panel.replaceChildren();
    let anchor = -1;
    const boxes = items.map((item,index) => {
      const row = node('article',undefined,'relay-item relay-card');
      const meta = actions();
      const input = check(meta,'第 '+(index+1)+' 条');
      meta.append(badge(item.delivery_mode==='images_only'?'打包图集':kinds[item.kind]),node('strong',groupName(data,item.gid)),
        note([item.name,stamp(item.at)].filter(Boolean).join(' · ')));
      if (item.historical) meta.append(badge('历史'));
      if (item.archived) meta.append(badge('已归档',false,true));
      if (item.excluded) meta.append(badge('已排除',false,true));
      if (item.incomplete) meta.append(badge('内容不全，仅预览',false,true));
      const state = reviewState(item);
      const pending = state==='pending';
      const reason = state && reviewReason(item);
      if (state) meta.append(badge(reviewLabels[state],false,pending));
      if (item.queue?.status && !(item.archived && item.queue.status==='archived') && !(state && ['category_mismatch','review_pending','skipped'].includes(item.queue.status))) meta.append(badge(queueLabels[item.queue.status]||item.queue.status,item.queue.status==='sent',['model_unavailable','delivery_failed','delivery_uncertain','missing_context'].includes(item.queue.status)));
      input.onclick = e => {
        if (e.shiftKey && anchor>=0) range(anchor,index);
        anchor = index;
        update();
      };
      const scores = box('relay-scores');
      const ia = item.intake, oa = item.outbound;
      if (ia) {
        const tagLine = [categoryOf(item),ia.art_score!=null?'审美 '+ia.art_score:''].filter(Boolean).join(' · ');
        if (tagLine) scores.append(node('strong',tagLine));
        scores.append(scoreBar('初评'+(ia.legacy?'（旧版）':''),ia.score,ia.reason||ia.error,models[ia.model]||ia.model));
      } else {
        scores.append(reviewLine(item));
      }
      if (pending) scores.append(actions(node('strong','复评 —'),note(reason||'')));
      else if (oa) scores.append(scoreBar('复评'+(oa.legacy?'（旧版）':''),oa.score,oa.reason||oa.error,models[oa.model]||oa.model));
      if (reason && !pending && reason!==oa?.reason) scores.append(note(reason));
      scores.append(scoreBar('人工',item.manual_score ?? null,item.feedback?.map(f=>signalLabels[f.signal]||f.signal).join('、')||''));
      for (const [label,a] of [['初评',ia],['复评',oa]]) {
        if (!a) continue;
        const tags = [];
        if (a.origin==='repair') tags.push('历史补分，仅供审阅');
        else if (a.origin==='manual') tags.push('人工重评仅供审阅，不会自动投递');
        if (a.cached_from) tags.push('缓存复用');
        if (a.preference_used) tags.push('已参考偏好');
        if (tags.length) scores.append(note(label+' · '+tags.join(' · ')));
        if (a.last_error && Number.isInteger(a.score) && !(pending && a===oa)) scores.append(note(label+'最近一次失败，保留上次有效分 · '+a.last_error));
      }
      if (!state && item.queue?.skip_reason && item.queue.status!=='sent') scores.append(note(item.queue.skip_reason));
      for (const dst of item.deliveries||[]) {
        scores.append(box('relay-row',note(groupName(data,dst.target)),status(dst.status)));
      }
      const quick = actions(
        button('喜欢',() => data.act('feedback',{item_id:item.id,signal:'like'})),
        button('不喜欢',() => data.act('feedback',{item_id:item.id,signal:'dislike'})),
        button('顶级好屎',() => data.act('feedback',{item_id:item.id,signal:'top_tier'})),
        button('没槽点',() => data.act('feedback',{item_id:item.id,signal:'not_funny'})),
        button('修正分类',() => fixCategoryDialog(data,item)),
        button('缺少上下文',() => data.act('feedback',{item_id:item.id,signal:'needs_context'})),
        button('人工评分',() => feedbackScoreDialog(data,item)),
        button('重新评分',() => rescoreDialog(data,item)),
        button('详情',() => itemDetailModal(data,item))
      );
      if (!corrected(item)) quick.append(button('手动发送',() => preview(data,item),{disabled:!canSend(data,[item])}));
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
          d => data.act('delete',{ids,confirmed:true},d),dangerous),{danger:true,disabled}));
      if (!picked.some(corrected)) tools.append(button('预览发送',() => preview(data,picked[0]),{primary:true,disabled:!canSend(data,picked)}));
    }
    update();
    if (!items.length) empty(panel,gid.value || kind.value || category.value || reviewStatus.value || intakeOrigin.value || query.value.trim()
      ? '没有匹配的素材。请更改筛选条件。'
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
    ? '当前已启用 V2，入库模型为 '+(intakeModels[data.v2?.intake_model]||'Qwen')+'，默认出库模型为 '+(outboundModels[data.v2?.default_outbound_model]||'GPT')+'。GPT 调用计入独立额度上限。'
    : autoReview;
  const dynReviewScope = v2On
    ? '初评确定分类。仅初评分类的涩图规则跳过复评和分数门槛。其他规则按出库方式筛选。初评结果由启用规则共享使用。历史补拉与人工重评仅更新评分，不会触发自动发送。'
    : reviewScope;
  const help = node('details');
  help.append(node('summary','自动评分与素材管理说明'),box('relay-stack',note(dynAutoReview),note(reviewPolicy),
    note(staging),note('一次只能预览发送一件素材。勾选首尾后点「连续选择」可批量排除、恢复或删除。')));
  filters.append(head('素材库',more('reassessment','新旧评分对比'),more('sources','管理来源群')),controls,actions(summary,note(dynReviewScope)),help);
  if (!available(data)) filters.append(more('blind','完成盲测并选定模型后可发送'));
  await load(0);
  return box('relay-stack',...catchupBanners(data),filters,tools,panel,nav);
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
      const state = reviewState(item) || row.review_status;
      const pending = state==='pending';
      const tMap = row.target_statuses || {};
      const tList = row.targets || [];
      const sentCount = Object.values(tMap).filter(v => v==='sent').length;
      const statusText = row.status==='partial_sent'
        ? '部分成功 · '+sentCount+' / '+Math.max(tList.length, Object.keys(tMap).length)
        : (queueLabels[row.status]||row.status||'待审阅');
      const cardRow = box('relay-item relay-stack');
      const meta = actions(
        badge(kinds[item.kind]),
        node('strong','规则：'+row.rule_name)
      );
      if (!state || !['category_mismatch','review_pending','skipped'].includes(row.status)) {
        meta.append(badge(statusText, row.status==='sent', ['partial_sent','delivery_failed','delivery_uncertain','missing_context'].includes(row.status)));
      }
      const label = row.display_category ?? categoryOf(item,row.intake_category);
      if (label) meta.append(badge(label));
      if (state) meta.append(badge(reviewLabels[state],false,pending));
      if (row.intake_score != null) meta.append(badge((models[row.intake_model]||row.intake_model||'')+' 初评 '+row.intake_score+' 分'));
      if (row.intake_art_score != null) meta.append(badge('审美 '+row.intake_art_score));
      cardRow.append(
        meta,
        note('来源群：'+groupName(data,row.gid)+'　目标群：'+(tList.map(t => row.target_names?.[t] || groupName(data,t)).join('、') || '未配置')),
        content(item)
      );
      if (row.intake_reason) cardRow.append(note('初评理由：'+row.intake_reason));
      if (state) cardRow.append(note(row.review_reason || reviewReason(item) || row.skip_reason || ''));
      else if (row.skip_reason) cardRow.append(note('状态说明：'+row.skip_reason));
      if (Object.keys(tMap).length) {
        const perTargetBox = box('relay-stack');
        for (const [tid, tst] of Object.entries(tMap)) {
          const tRow = actions(
            node('span', row.target_names?.[tid] || groupName(data,tid)),
            badge(queueLabels[tst]||tst, tst==='sent', ['delivery_failed','delivery_uncertain'].includes(tst))
          );
          if (tst === 'delivery_failed' && !state && !corrected(item)) {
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
      const controls = actions();
      if (!corrected(item)) controls.append(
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
        ),{...primary,disabled:!!state || row.status!=='waiting_manual' || !row.rule_enabled || !tList.length}),
        button('预览发送',() => preview(data,item),{disabled:!!state || !canSend(data,[item])})
      );
      controls.append(
        button('仅喜欢',() => data.act('feedback',{item_id:row.item_id,signal:'like'})),
        button('重新评分',() => rescoreDialog(data,item)),
        button('拒绝本规则',() => data.act('manual_decision',{item_id:row.item_id,rule_id:row.rule_id,decision:'reject'}),dangerous),
        button('全局排除',() => confirmAction('全局排除素材','这将排除该素材在全部规则下的候选并取消所有待发送记录，确认继续？','确认全局排除',d => data.act('manual_decision',{item_id:row.item_id,decision:'exclude_global'},d),dangerous),dangerous)
      );
      cardRow.append(controls);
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

export async function review(data) {
  const {reassessment} = await import('./reassessment.js');
  return reassessment(data,reviewQueue);
}

export { library };
