import {
  actions, categoryLabel, available, badge, box, button, card, confirmAction, groupLabel, head, jobs,
  modal, models, modelScope, more, node, note, primary, progress, select, stamp, standard
} from './shared.js';
import { content } from './materials.js';

function compare(data,round) {
  const panel = card('');
  panel.classList.add('relay-stack');
  const columns = box('relay-columns');
  for (const key of ['a','b']) {
    const panel = box('relay-option',node('h3','方案 '+key.toUpperCase()));
    if (round[key].category && round[key].items.length) panel.append(badge(categoryLabel(round[key].category)));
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
        if (pick.category) option.append(badge(categoryLabel(pick.category)));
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

function refreshBlind(root, data, next) {
if (!data.blind.results && !next.blind.results &&
    data.blind.current?.id===next.blind.current?.id && data.blind.voted===next.blind.voted) {
  Object.assign(data,next);
  const sections = root.firstElementChild;
  const panel = blindPanel(data), tasks = jobs(data);
  if (!sections.firstElementChild.isEqualNode(panel)) sections.firstElementChild.replaceWith(panel);
  if (!sections.lastElementChild.isEqualNode(tasks)) sections.lastElementChild.replaceWith(tasks);
} else {
  Object.assign(data,next);
  root.replaceChildren(blind(data));
}
}

export { blind, refreshBlind };
