const U = window.KurisuUI;
const {href} = window.KurisuRelay;
const {node, link, button, card, field, select, badge, empty, stamp, api, live} = U;

const outboundModels = {gpt:'GPT 独立复评', qwen:'Qwen 独立复评', local:'本地规则', manual:'人工审核'};
const intakeModels = {qwen:'Qwen（默认）', gpt:'GPT', paused:'暂停评分'};
const queueLabels = {
  review_pending:'待核', skipped:'已跳过', archived:'已归档',
  collected:'已采集', pending_intake:'等待初评', intake_done:'初评完成',
  pending_context:'等待上下文', pending_outbound:'等待复评', outbound_done:'复评完成',
  pending_delivery:'等待投递', in_outbox:'已进入 Outbox', sending:'发送中',
  sent:'已确认发送', partial_sent:'部分成功', intake_below:'初评未达标',
  category_mismatch:'超出规则范围', missing_context:'缺少上下文', outbound_below:'复评未达标',
  duplicate:'重复素材', waiting_quota:'等待额度',
  waiting_intake_quota:'等待入库额度', waiting_outbound_quota:'等待复评额度',
  waiting_delivery_quota:'等待目标群限流恢复', waiting_vision:'等待视觉恢复',
  model_unavailable:'模型暂不可用',
  excluded:'人工排除', revoked:'授权已撤销', expired:'素材已过期',
  delivery_failed:'投递失败', delivery_uncertain:'投递结果不确定',
  review_only:'仅供审阅', waiting_manual:'待人工审核', cancelled:'已取消'
};
const signalLabels = {
  like:'喜欢', dislike:'不喜欢', top_tier:'顶级好屎', not_funny:'没槽点',
  wrong_category:'分类错误', needs_context:'缺少上下文', manual_score:'人工评分', exclude:'排除'
};
const lanes = {fun:'屎',art:'涩图'};
const allCats = Object.values(lanes);
const reviewLabels = {pending:'待核',skipped:'已跳过'};
function categoryLabel(value) {
  if (!value || ['普通内容','普通日常','普通图片','普通照片','普通截图','壁纸','反应表情','单纯情绪表达','反应动图','无法辨认','无法分类','未评分','未分类'].includes(value)) return '';
  return ['涩图','瑟图','插画','二次元插画','艺术创作','写真','成人Cosplay','公开成人写真','写真待核'].includes(value) ? lanes.art : lanes.fun;
}

const kinds = {forward:'合并转发', image:'图片'};
const supported = item => Object.hasOwn(kinds,item.kind);
const scope = '只采集合并转发和纯图片消息（单图、多图、梗图、GIF）。普通群聊不单独入库，仅在理解素材需要时临时提取匿名关联讨论。';
const standard = '有槽点就搬，不要求笑点。看完想发给群友吐槽的发言、截图、梗图、漫画、新闻、动图或图文打包都可以。结合具体槽点、分享欲、上下文完整性和主人偏好独立评分。纯反应表情不转发，有独立梗或槽点的表情可选。只有理解内容确实需要缺失的讨论时才补上下文。';
const standards = {fun:standard,art:'只选非露骨的二次元插画，按画面质量、构图和创意评分，不要求有笑点。排除真人照片、露骨内容、聊天截图和表情包。'};
const artScope = '默认只收非露骨的二次元插画。普通作品无需提供出处或年龄证明。排除未成年人性化描绘、偷拍、私密影像泄露和露骨内容。打包图集只发全部原图，不含聊天文字。待核素材不能投递。请为每个来源群授权图片外发并使用视觉模型，投递仅限已授权的目标群。';
const staging = '素材库暂存候选，入库不代表入选。Qwen 先看整件图片，两次都判为纯表情时不入库，有分歧时仅待核。';
const autoReview = '选定 Qwen 并授权来源群使用模型后，新采集和手动补拉的素材会自动评分，不调用 GPT。图片需另行授权，每条最多发送 5 张预览图。';
const reviewPolicy = '「屎」看槽点和分享价值，不要求笑点。「涩图」看画面质量，按欣赏画面的主要目的分类，普通作品不要求专业构图。仅初评分类的规则不复评，分数仅供参考。成人 Cosplay 和公开成人写真仅限已授权的规则。排除素材后，已有分数会保留，未评分的不会再送给模型。';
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
const more = (key, label) => {
  const anchor = link(label, href(key), 'control-link');
  anchor.setAttribute('aria-label',label);
  return anchor;
};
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

function jobs(data) {
  const list = card('后台任务');
  const labels = {backfill:'历史补拉', probe:'模型探测', blind_start:'盲测', trial:'规则试运行', send:'手动发送',compression:'图片压缩'};
  for (const job of data.jobs) {
    list.append(box('relay-row',box('',node('strong',labels[job.action] || job.action),
      note(stamp(job.at) + ' · ' + job.message)),status(job.status)));
  }
  if (!data.jobs.length) list.append(note('暂无后台任务'));
  return list;
}

export {
  actions, allCats, categoryLabel, reviewLabels, api, artScope, autoReview, available, badge, box, button, card, check,
  confirmAction, dangerous, empty, field, groupLabel, groupName, head, href, intakeModels,
  jobs, kinds, lanes, link, live, modal, models, modelScope, more, multi, node, note,
  outboundModels, primary, progress, queueLabels, reviewPolicy, reviewScope, scope, select,
  signalLabels, staging, stamp, standard, standards, status, statuses, supported, targets,
  U
};
