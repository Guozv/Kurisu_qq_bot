import {
  actions, artScope, available, badge, box, button, card, check, confirmAction, dangerous,
  empty, field, groupLabel, groupName, head, jobs, kinds, lanes, modal, models, modelScope,
  more, multi, node, note, outboundModels, primary, select, stamp, standards, statuses,
  supported, targets
} from './shared.js';
import { decisionHistory, decisionRow } from './records.js';
import { canSend, content, corrected, preview, reviewState } from './materials.js';

const portraitStandard = '按主要分享目的识别涩图。二次元插画、成人 Cosplay 和公开成人写真以欣赏画面为主即可，不要求笑点、专业构图或出处证明。排除普通随拍、表情和聊天截图。';
const artDefaults = new Set(['',standards.art,portraitStandard,'选非露骨的二次元插画、成人 Cosplay 和公开成人写真。按主体表现、造型、构图、光影和画质评分，无需笑点。排除生活随拍、私人影像、年龄或公开属性存疑的敏感照片、聊天截图和表情包。','只选二次元插画，按画面质量、构图和创意评分，不要求有笑点。排除聊天截图和表情包。']);

function ruleEditor(data,r={}) {
  const d = modal(r.id?'编辑规则':'新建规则');
  const form = node('form',undefined,'relay-stack');
  form.onsubmit = e => e.preventDefault();
  d.body.append(form);
  Object.assign(field(form,'规则名称','name',r.name),{required:true,maxLength:48});
  const lane = select(form,'精选分类','lane',Object.entries(lanes),r.lane || 'fun');
  form.append(note('同一来源群可分别建两条规则。切换分类会清空目标群并关闭自动转发。'));
  const artPanel = box('relay-stack');
  const portraits = check(artPanel,'同时接收成人 Cosplay 和公开成人写真',r.lane==='art' && !!r.art_portraits);
  const albums = check(artPanel,'允许合并转发中的单图或多图（可含聊天）',portraits.checked && !!r.art_albums);
  artPanel.append(note(artScope));
  const intakeOnly = check(artPanel,'仅初评分类',r.lane==='art' && !!r.art_intake_only);
  intakeOnly.name = 'art_intake_only';
  const intakeNote = note('');
  const intakeScope = note('仅对新素材生效。旧分数和复评标准会保留，不参与自动筛选。人工补发仍按原规则执行。');
  artPanel.append(intakeNote,intakeScope);
  form.append(artPanel);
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
    return input;
  }
  const scoring = pair();
  const model = select(scoring,'筛选模型','model',Object.entries(models),r.model || data.blind.model);
  const outModel = select(scoring,'出库方式（V2）','outbound_model',Object.entries(outboundModels),r.outbound_model || data.v2?.default_outbound_model || 'gpt');
  const thrRow = pair();
  const intakeThreshold = number(thrRow,'入库初筛门槛','intake_threshold',50,0,100);
  const threshold = number(thrRow,'最终发送门槛','threshold',lane.value==='art'?70:75,1,100);
  const thresholdDrafts = {fun:75,art:70};
  const updateScoring = () => {
    const manual = outModel.value==='manual';
    intakeOnly.disabled = manual || lane.value!=='art';
    if (intakeOnly.disabled) intakeOnly.checked = false;
    outModel.disabled = intakeThreshold.disabled = threshold.disabled = intakeOnly.checked;
    intakeScope.hidden = !intakeOnly.checked;
    intakeNote.textContent = manual ? '人工审核与仅初评分类不能同时启用。如需切换，请先更改出库方式。' : '初评确认属于涩图且符合接收范围即可通过，不再复评，分数仅供参考。仍保留表情预检、授权检查、去重和限流。';
  };
  outModel.onchange = intakeOnly.onchange = updateScoring;
  const v2Opts = pair();
  number(v2Opts,'自动发送最大素材年龄（小时）','max_auto_age_hours',6,1,72);
  const ctxOn = check(form,'按需补充上下文',r.context_enabled ?? true);
  const prefOn = check(form,'允许使用主人审美偏好样例',r.preferences_enabled ?? true);
  const ocr = check(form,'启用图片 OCR（本地识别图中文字）',r.image_ocr ?? true);
  const ocrNote = note('');
  form.append(ocrNote,note('每轮最多向模型提供 5 张预览，长图切片和动图帧都计入上限。打包的屎匿名整包发送，涩图只发全部原图，可能包括模型没有看到的图片和动图帧。'));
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
    const art = lane.value==='art';
    artPanel.hidden = !art;
    updateScoring();
    albums.disabled = !portraits.checked;
    if (!portraits.checked) albums.checked = false;
    text.placeholder = art && portraits.checked ? portraitStandard : standards[lane.value];
    if (art && artDefaults.has(text.value.trim())) text.value = text.placeholder;
    typePanel.hidden = art;
    guidance.hidden = art;
    guidance.textContent = modelScope;
    gate();
  };
  portraits.onchange = displayLane;
  lane.onchange = () => {
    thresholdDrafts[current] = threshold.value;
    threshold.value = thresholdDrafts[lane.value];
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
      ...(lane.value==='art'?{art_intake_only:intakeOnly.checked}:{}),
      threshold:threshold.value,intake_threshold:intakeThreshold.value,
      outbound_model:outModel.value,context_enabled:ctxOn.checked,preferences_enabled:prefOn.checked,
      art_portraits:lane.value==='art' && portraits.checked,art_albums:lane.value==='art' && albums.checked,
      sources:from(),targets:to(),kinds:lane.value==='art'?(albums.checked?['image','forward']:['image']):types()};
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

function rules(data) {
  const panel = card('');
  panel.append(head('转发规则',button('新建规则',() => ruleEditor(data),primary)),
    note(available(data)?'试运行会调用选定模型，结果标记为试运行，不会投递。':'尚未选定模型。试运行只检查本地条件，不判断分享价值、不评分、不投递。'));
  const names = ids => ids.map(id => groupName(data,id)).join('、');
  for (const r of data.rules) {
    const ref = {id:r.id,rev:r.rev};
    const scope = lanes[r.lane || 'fun'];
    const scoring = r.lane==='art' && r.art_intake_only ? '仅初评分类 · 分数仅供参考' : r.threshold+' 分起';
    const desc = box('',actions(node('h3',r.name),badge(scope),badge(r.enabled?'已开启':'已关闭',r.enabled)),
      note(names(r.sources)+' → '+names(r.targets)),
      note(models[r.model]+' · 图片 OCR '+(r.image_ocr===false?'关闭':'开启')+' · '+scoring+' · 延迟 '+r.delay+' 秒 · 每小时最多 '+r.hourly+' 批'));
    if (r.lane==='art') desc.append(note(r.art_portraits
      ? '接收二次元插画、成人 Cosplay 和公开成人写真'+(r.art_albums?' · 允许打包图集，仅发全部原图':'')
      : '仅接收二次元插画'));
    const run = button('试运行',() => data.act('trial',ref));
    const toggle = button(r.enabled?'停用':'启用',() => confirmAction(r.enabled?'停用规则':'启用自动转发',
      scope+' · '+r.name+' · '+names(r.sources)+' → '+names(r.targets),r.enabled?'确认停用':'确认启用',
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
  if (!data.rules.length) empty(panel,'还没有规则。同一来源可分别新建「屎」和「涩图」规则，为两类内容各自勾选目标群。');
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
      if (reviewState(material)==='pending' || (pick.review_status ?? (pick.category==='写真待核'?'pending':''))==='pending') continue;
      const rule = data.rules.find(r => r.id===pick.rule_id);
      const portrait = pick.is_portrait ?? ['成人Cosplay','公开成人写真','写真'].includes(pick.category);
      if (portrait && !(lane==='art' && rule?.lane==='art' && rule.art_portraits && rule.sources.includes(material.gid))) continue;
      if (lane==='art' && material.kind!=='image' &&
          !(material.art_album===true && rule?.lane==='art' && rule.art_portraits && rule.art_albums && rule.kinds.includes('forward') && rule.sources.includes(material.gid))) continue;
      const item = card('');
      item.classList.add('relay-stack');
      item.append(head(rule?.name || pick.rule || lanes[lane],badge(outcome[pick.status] || statuses[pick.status] || pick.status,pick.status==='queued')),
        actions(badge(lanes[lane]),note((material.art_album?'打包图集 · ':'')+stamp(pick.at)+' · '+(pick.score==null?'未评分':pick.score+' 分'))),
        node('p',pick.reason),content(material));
      const controls = actions();
      if (!corrected(material) && pick.review_status!=='skipped' && ['trial','picked','queued'].includes(pick.status)) controls.append(button('预览发送',() => preview(data,material,pick),
        {disabled:!pick.id || !canSend(data,pick.items,pick)}));
      controls.append(button('排除素材',() => data.act('exclude',{ids:pick.ids,excluded:true})));
      item.append(controls);
      list.append(item);
    }
    if (!list.childElementCount) empty(list,lane==='art'?artScope:'此分类暂无精选。可用暂存素材试运行，或启用规则后等待新素材。');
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

export { picks, rules };
