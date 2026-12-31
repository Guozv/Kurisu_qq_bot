import {
  actions, api, badge, box, button, card, check, empty, field, groupName, head, kinds, live,
  modal, more, node, note, primary, queueLabels, reviewLabels, signalLabels, stamp, statuses, U
} from './shared.js';
import { content, reactionInfo, thumbnail } from './materials.js';

function stage(label,old,current) {
  const score = rating => label==='复评' && rating?.review_status==='pending' ? null : rating?.score;
  const before = score(old), after = score(current);
  const title = actions(node('strong',label));
  if (before!=null && after!=null) {
    const delta = after-before;
    title.append(node('b',(delta>0?'+':'')+delta,delta>0?'gain':delta<0?'loss':'relay-note'));
  }
  function ratingLine(version,rating) {
    const row = box('',node('span',version+' ','relay-note'),node('b',(rating?.category || '—')+' · '+(score(rating) ?? '—')));
    if (rating?.review_status) row.append(' · '+reviewLabels[rating.review_status]);
    else if (rating?.recommend!=null) row.append(rating.recommend?' · 推荐':' · 不推荐');
    reactionInfo(row,rating);
    if (rating?.reason) row.append(note(rating.reason));
    return row;
  }
  return box('relay-diff-stage',title,ratingLine('旧',old),ratingLine('新',current));
}

function comparison(data,row,batchId) {
  const article = node('article',undefined,'relay-diff');
  const preview = node('button',undefined,'relay-diff-preview');
  preview.type = 'button';
  preview.setAttribute('aria-label','预览素材');
  const first = row.nodes.find(part => part.images.length)?.images[0];
  if (first) preview.append(thumbnail(row.gid,first));
  preview.append('预览');
  preview.onclick = () => modal('素材预览').body.append(content(row,true));
  const verdict = batchId ? (row.recommended?'重审推荐':'重审未推荐') : (row.recommended?'新版会入选':'新版未入选');
  const tags = actions(row.status==='completed'
    ? badge(verdict,row.recommended)
    : badge(queueLabels[row.status] || statuses[row.status] || row.status,false,row.status==='failed'));
  if (batchId) tags.prepend(badge(row.sent?'曾发送':'无发送记录'));
  if (row.archived) tags.prepend(badge('原记录已归档'));
  const meta = box('',tags,node('strong',groupName(data,row.gid)),note(kinds[row.kind]+' · '+stamp(row.at)));
  if (row.status.startsWith('pending_') && row.attempts>0) {
    meta.append(note('尝试 '+row.attempts+' 次 · 下次 '+stamp(row.next_attempt_at)));
  }
  const result = box('relay-diff-outcome',box('',node('b',batchId?'原判断　':'原落选原因　'),row.old_reason || '未记录'));
  if (row.reason) result.append(box('',node('b','新版判断　'),row.reason));
  article.append(box('relay-diff-source',preview,meta),stage('初评',row.old_intake,row.new_intake),
    stage('复评',row.old_outbound,row.new_outbound),result);
  if (batchId) article.append(feedback(data,row,batchId));
  return article;
}

function feedback(data,row,batchId) {
  const labels = actions(badge(row.reviewed?'本轮已审':'本轮未审',row.reviewed));
  if (row.signal) labels.append(node('span','偏好 · '+signalLabels[row.signal]));
  if (row.manual_score!=null) labels.append(node('span','人工分 · '+row.manual_score));
  const line = box('relay-diff-outcome',labels);
  if (row.status!=='completed') {
    line.append(note('重审未完成，暂不可评分'));
    return line;
  }
  const ids = new Map();
  const disabled = data.writable===false;
  async function save(signal,manual_score,d) {
    if (disabled || data.pending || !live(data.token)) return;
    const params = {item_id:row.id,recent_batch:batchId,signal};
    if (manual_score!=null) params.manual_score = manual_score;
    const key = JSON.stringify(params);
    if (!ids.has(key)) ids.set(key,crypto.randomUUID());
    await data.act('feedback',params,d,ids.get(key));
    ids.delete(key);
  }
  function scoreDialog() {
    const d = modal('人工评分');
    const score = field(d.body,'人工评分（0–100 整数）','manual_score',row.manual_score ?? '','number');
    score.required = true;
    score.min = 0;
    score.max = 100;
    score.step = 1;
    d.action('保存评分',() => {
      if (!score.reportValidity()) return;
      return save('manual_score',score.valueAsNumber,d);
    },primary);
    score.focus();
  }
  line.append(actions(button('喜欢',() => save('like'),{disabled}),
    button('不喜欢',() => save('dislike'),{disabled}),button('人工评分',scoreDialog,{disabled})));
  return line;
}

function progress(batch,recent) {
  const bar = node('progress');
  bar.setAttribute('aria-label',recent?'重审进度':'重评进度');
  bar.max = batch.total || 1;
  bar.value = batch.completed;
  const labels = {running:'处理中',completed:'已完成',paused:'已暂停'};
  if (recent) {
    const reviewed = node('progress');
    reviewed.setAttribute('aria-label','我的审阅进度');
    reviewed.max = bar.max;
    reviewed.value = batch.reviewed;
    return box('relay-progress',
      box('relay-head',actions(node('strong','重审 '+batch.completed+' / '+batch.total),
        badge(labels[batch.status],batch.status==='completed')),
        note('推荐 '+batch.recommended+' · 跳过 '+batch.skipped+' · 失败 '+batch.failed)),bar,
      box('relay-head',node('strong','我已审 '+batch.reviewed+' / '+batch.total),
        note(stamp(batch.started_at)+' 开始'+(batch.include_archived?' · 含已归档素材':' · 未归档素材（含已发）'))),reviewed,
      note('反馈只记录偏好或人工分，不改原评分，不发送。'));
  }
  return box('relay-progress',
    box('relay-head',actions(badge(labels[batch.status],batch.status==='completed'),node('strong',batch.completed+' / '+batch.total)),
      note('新版会入选 '+batch.recommended+' · 跳过 '+batch.skipped+' · 失败 '+batch.failed)),
    bar,note('最近 24 小时 · '+stamp(batch.window_start)+' 至 '+stamp(batch.window_end)+'（北京时间） · '+stamp(batch.started_at)+' 开始'),
    note('一次性对比，仅供审阅。新版推荐不会改写原评分、解除归档或发送素材。分差为新分减旧分。'));
}

export async function reassessment(data,reviewQueue=null) {
  const recent = !!reviewQueue, size = recent ? 20 : 30;
  const root = box('relay-stack'), tabs = box('segmented'), body = box('relay-stack');
  const header = card(''), summary = box(''), controls = box('relay-head'), nav = actions(), panel = card('');
  const filters = actions(), next = actions();
  const unrated = recent && check(filters,'只看未审');
  const recommended = check(filters,recent?'只看推荐':'只看原来被拦、新版推荐');
  controls.append(filters,nav);
  if (!recent) header.append(head('Qwen 隔离重评',more('library','返回素材库')));
  header.append(summary,controls);
  body.append(header,panel);
  if (recent) body.append(next);
  root.append(body);
  let currentOffset = 0, previousBatch = null;
  async function switchView(queue) {
    if (data.pending || !live(data.token)) return;
    root.inert = true;
    try {
      if (queue) {
        ++seq;
        clearTimeout(timer);
        U.state.timers.delete(timer);
        const original = await reviewQueue(data);
        root.replaceChildren(tabs,original);
      } else {
        root.replaceChildren(tabs,body);
        await load(currentOffset);
      }
      setTabs(queue);
    } finally {
      root.inert = false;
    }
  }
  function setTabs(queue) {
    const buttons = [button('最近重审',() => switchView(false)),button('原待审核队列',() => switchView(true))];
    buttons.forEach((b,i) => b.setAttribute('aria-pressed',String(!!i===queue)));
    tabs.replaceChildren(...buttons);
  }
  if (recent) {
    tabs.setAttribute('role','group');
    tabs.setAttribute('aria-label','审核视图');
    setTabs(false);
    root.prepend(tabs);
  }
  let seq = 0, timer, previous = [];
  function schedule(offset) {
    timer = setTimeout(() => {
      U.state.timers.delete(timer);
      if (!live(data.token)) return;
      if (data.pending || document.hidden || document.querySelector('dialog[open]')) return schedule(offset);
      load(offset,true);
    },5000);
    U.state.timers.add(timer);
  }
  async function load(offset,poll=false) {
    const request = ++seq;
    clearTimeout(timer);
    U.state.timers.delete(timer);
    if (!poll) {
      panel.replaceChildren(note('正在读取…'));
      nav.replaceChildren();
      next.replaceChildren();
    }
    const params = new URLSearchParams({offset,limit:size,recommended:recommended.checked});
    try {
      if (recent) params.set('unrated',unrated.checked);
      const {batch,items,total} = await api((recent?'relay/recent-review?':'relay/reassessment?')+params);
      if (!live(data.token) || request!==seq) return;
      controls.hidden = !batch;
      panel.hidden = !batch;
      if (!batch) {
        if (recent) {
          const original = await reviewQueue(data);
          if (live(data.token) && request===seq) root.replaceChildren(original);
          return;
        }
        summary.replaceChildren(note('暂无重评批次。批次开始后可在此查看新旧评分。'));
        panel.replaceChildren();
        return;
      }
      if (recent && offset && offset>=total) return load(Math.max(0,Math.ceil(total/size)-1)*size);
      currentOffset = offset;
      const batchId = recent ? batch.id : null;
      if (recent) data.reload = () => load(offset,true);
      summary.replaceChildren(progress(batch,recent));
      if (recent) {
        next.replaceChildren();
        if (offset+size<total) next.append(button('继续下一页',() => {
          tabs.scrollIntoView({block:'start'});
          return load(offset+size);
        }));
      }
      nav.replaceChildren(node('strong','共 '+total+' 件'),button('上一页',() => load(offset-size),{disabled:!offset}),
        note('第 '+(offset/size+1)+' / '+Math.max(1,Math.ceil(total/size))+' 页'),
        button('下一页',() => load(offset+size),{disabled:offset+size>=total}));
      // Preserve focused previews and avoid downloading unchanged no-store images on each poll.
      if (poll && batchId===previousBatch && items.length && items.length===previous.length) {
        items.forEach((item,index) => {
          if (JSON.stringify(item)!==JSON.stringify(previous[index])) {
            panel.children[index].replaceWith(comparison(data,item,batchId));
          }
        });
      } else {
        panel.replaceChildren(...items.map(item => comparison(data,item,batchId)));
      }
      previous = items;
      previousBatch = batchId;
      if (!items.length) empty(panel,recent?'当前筛选下暂无素材':recommended.checked?'暂无新版推荐的素材':'本批次暂无素材');
      if (batch.status==='running') schedule(offset);
    } catch (e) {
      if (!live(data.token) || request!==seq) return;
      panel.hidden = false;
      panel.replaceChildren(note(e.message),button('重新读取',() => load(offset)));
    }
  }
  recommended.onchange = () => load(0);
  if (unrated) unrated.onchange = () => load(0);
  await load(0);
  return root;
}
