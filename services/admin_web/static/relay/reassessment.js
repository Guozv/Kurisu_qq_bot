import {
  actions, api, badge, box, button, card, check, empty, groupName, head, kinds, live,
  modal, more, node, note, queueLabels, reviewLabels, stamp, statuses, U
} from './shared.js';
import { content, reactionInfo, thumbnail } from './materials.js';

const size = 30;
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

function comparison(data,row) {
  const article = node('article',undefined,'relay-diff');
  const preview = node('button',undefined,'relay-diff-preview');
  preview.type = 'button';
  preview.setAttribute('aria-label','预览素材');
  const first = row.nodes.find(part => part.images.length)?.images[0];
  if (first) preview.append(thumbnail(row.gid,first));
  preview.append('预览');
  preview.onclick = () => modal('素材预览').body.append(content(row,true));
  const tags = actions(row.status==='completed'
    ? badge(row.recommended?'新版会入选':'新版未入选',row.recommended)
    : badge(queueLabels[row.status] || statuses[row.status] || row.status,false,row.status==='failed'));
  if (row.archived) tags.prepend(badge('原记录已归档'));
  const meta = box('',tags,node('strong',groupName(data,row.gid)),note(kinds[row.kind]+' · '+stamp(row.at)));
  if (row.status.startsWith('pending_') && row.attempts>0) {
    meta.append(note('尝试 '+row.attempts+' 次 · 下次 '+stamp(row.next_attempt_at)));
  }
  const result = box('relay-diff-outcome',box('',node('b','原落选原因　'),row.old_reason || '未记录'));
  if (row.reason) result.append(box('',node('b','新版判断　'),row.reason));
  article.append(box('relay-diff-source',preview,meta),stage('初评',row.old_intake,row.new_intake),
    stage('复评',row.old_outbound,row.new_outbound),result);
  return article;
}

function progress(batch) {
  const bar = node('progress');
  bar.setAttribute('aria-label','重评进度');
  bar.max = batch.total || 1;
  bar.value = batch.completed;
  const labels = {running:'处理中',completed:'已完成',paused:'已暂停'};
  return box('relay-progress',
    box('relay-head',actions(badge(labels[batch.status],batch.status==='completed'),node('strong',batch.completed+' / '+batch.total)),
      note('新版会入选 '+batch.recommended+' · 跳过 '+batch.skipped+' · 失败 '+batch.failed)),
    bar,note('最近 24 小时 · '+stamp(batch.window_start)+' 至 '+stamp(batch.window_end)+'（北京时间） · '+stamp(batch.started_at)+' 开始'),
    note('一次性对比，仅供审阅。新版推荐不会改写原评分、解除归档或发送素材。分差为新分减旧分。'));
}

export async function reassessment(data) {
  const header = card(''), summary = box(''), controls = box('relay-head'), nav = actions(), panel = card('');
  const recommended = check(controls,'只看原来被拦、新版推荐');
  controls.append(nav);
  header.append(head('Qwen 隔离重评',more('library','返回素材库')),summary,controls);
  let seq = 0, timer, previous = [];
  function schedule(offset) {
    timer = setTimeout(() => {
      U.state.timers.delete(timer);
      if (!live(data.token)) return;
      if (document.hidden || document.querySelector('dialog[open]')) return schedule(offset);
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
    }
    const params = new URLSearchParams({offset,limit:size,recommended:recommended.checked});
    try {
      const {batch,items,total} = await api('relay/reassessment?'+params);
      if (!live(data.token) || request!==seq) return;
      controls.hidden = !batch;
      panel.hidden = !batch;
      if (!batch) {
        summary.replaceChildren(note('暂无重评批次。批次开始后可在此查看新旧评分。'));
        panel.replaceChildren();
        return;
      }
      summary.replaceChildren(progress(batch));
      nav.replaceChildren(node('strong','共 '+total+' 件'),button('上一页',() => load(offset-size),{disabled:!offset}),
        note('第 '+(offset/size+1)+' / '+Math.max(1,Math.ceil(total/size))+' 页'),
        button('下一页',() => load(offset+size),{disabled:offset+size>=total}));
      // Preserve focused previews and avoid downloading unchanged no-store images on each poll.
      if (poll && items.length && items.length===previous.length) {
        items.forEach((item,index) => {
          if (JSON.stringify(item)!==JSON.stringify(previous[index])) {
            panel.children[index].replaceWith(comparison(data,item));
          }
        });
      } else {
        panel.replaceChildren(...items.map(item => comparison(data,item)));
      }
      previous = items;
      if (!items.length) empty(panel,recommended.checked?'暂无新版推荐的素材':'本批次暂无素材');
      if (batch.status==='running') schedule(offset);
    } catch (e) {
      if (!live(data.token) || request!==seq) return;
      panel.replaceChildren(note(e.message),button('重新读取',() => load(offset)));
    }
  }
  recommended.onchange = () => load(0);
  await load(0);
  return box('relay-stack',header,panel);
}
