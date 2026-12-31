import {
  actions, badge, box, card, empty, groupName, head, lanes, modal, models, more, node,
  note, select, stamp, status
} from './shared.js';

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
  if (!latest) heading.append(note(lanes(data.rules.find(r => r.id===item.rule_id)?.art_portraits)[item.lane]));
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

export { decisionHistory, decisionRow, deliveries };
