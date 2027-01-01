import {
  actions, autoReview, available, badge, box, button, card, check, confirmAction, dangerous,
  empty, field, groupLabel, head, href, intakeModels, jobs, link, modal, more, node, note,
  outboundModels, primary, progress, reviewPolicy, reviewScope, scope, select, U
} from './shared.js';
import { decisionHistory, deliveries } from './records.js';

const textNotice = '默认将已授权的普通文字原文发送给第三方 Qwen，可能包含昵称、QQ 号和联系方式。凭据另行遮盖。脱敏仍可能漏识别。GPT、图片授权与目标群匿名转发策略不变。';

function compressionCard(data) {
  const cfg = data.compression;
  const panel = card('');
  const label = cfg.enabled
    ? '单图最多 '+cfg.target_kib/1024+' MiB · '+(cfg.max_edge ? '最长边 '+cfg.max_edge+' px' : '按需缩放')
    : '已关闭 · 超过 8 MiB 的单图会停止重试';
  panel.append(head('图片压缩',button('调整图片大小',()=>{
    const d=modal('调整图片大小');
    const enabled=check(d.body,'自动压缩搬运图片',cfg.enabled);
    const target=field(d.body,'单图上限（MiB）','target_mib',cfg.target_kib/1024,'number');
    const edge=field(d.body,'最长边（像素）','max_edge',cfg.max_edge,'number');
    Object.assign(target,{min:'0.25',max:'8',step:'any'});
    Object.assign(edge,{min:'0',max:'8192',step:'1'});
    enabled.onchange=()=>{ target.disabled=edge.disabled=!enabled.checked; };
    enabled.onchange();
    d.body.append(note('单图上限 0.25 至 8 MiB。最长边填 0 表示按需缩放，也可填 320 至 8192。保持比例，不放大小图。'),
      note('仅影响新采集。原图最多临时读取 24 MiB，已达标的图片保持原样。无法完整保留动图或仍然超限时停止处理。不重试旧图。'));
    d.action('保存压缩设置',()=>{
      const target_kib=enabled.checked ? Number(target.value)*1024 : cfg.target_kib;
      const max_edge=enabled.checked ? Number(edge.value) : cfg.max_edge;
      if(!Number.isInteger(target_kib)||target_kib<256||target_kib>8192||!Number.isInteger(max_edge)||
          (enabled.checked && !edge.value)||(max_edge!==0&&(max_edge<320||max_edge>8192))) {
        throw new Error('请检查数值范围，大小需能换算成整 KiB。');
      }
      return data.act('compression',{rev:cfg.rev,confirmed:true,settings:{enabled:enabled.checked,target_kib,max_edge}},d);
    },primary);
  })),note(label));
  return panel;
}

function overview(data) {
  const stats = data.stats, blind = data.blind;
  const funnel = data.funnel || {}, quota = data.quota || {}, gptQ = quota.gpt || {};
  const v2 = data.v2 || {};
  const metrics = box('relay-metrics');
  for (const [label,value,key] of [
    ['今日采集',stats.today_collected,'library'],
    ['实时初评完成',funnel.intake_completed ?? stats.today_scored,'library'],
    ['初筛通过率',funnel.intake_completed?funnel.intake_pass_rate+'%':'—','queue'],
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
    ['待预检',stats.prescreen_pending ?? 0],['纯表情未入库',stats.prescreen_dropped ?? 0],
    ['预检等待中',stats.prescreen_waiting ?? '未上报'],
    ['预检最长等待',stats.prescreen_pending && stats.prescreen_oldest_seconds!=null ? stats.prescreen_oldest_seconds+' 秒':'—'],
    ['预检媒体失败',stats.prescreen_media_failed ?? '未上报'],['预检模型失败',stats.prescreen_model_failed ?? '未上报'],
    ['单图超限 · 停止重试',stats.prescreen_oversized ?? '未上报'],
    ['等待初评',jc.pending_intake || 0],['等待上下文',jc.pending_context || 0],
    ['等待复评',funnel.pending_outbound || 0],['待人工审核',funnel.pending_manual || 0],
    ['初评未达标',jc.intake_below || 0],['超出规则范围',jc.category_mismatch || 0],['待核',jc.review_pending || 0],['已跳过',jc.skipped || 0],
    ['缺少上下文',jc.missing_context || 0],['复评未达标',jc.outbound_below || 0],
    ['等待额度',(jc.waiting_quota||0)+(jc.waiting_intake_quota||0)+(jc.waiting_outbound_quota||0)+(jc.waiting_delivery_quota||0)],['仅供审阅',funnel.review_only || 0]
  ];
  const grid = box('relay-funnel');
  for (const [label,cnt] of stages) grid.append(box('relay-funnel-cell',node('span',label,'relay-note'),node('strong',String(cnt))));
  if (v2.enabled) {
    const total = funnel.intake_completed || 0;
    funnelCard.append(note('今日实时初评 '+total+' 条，其中 '+(funnel.intake_passed || 0)+' 条进入复评或人工审核。每条素材只计一次。'));
    const labels = {live:'实时', history:'历史', manual:'人工重评', repair:'旧分补齐'};
    const parts = (funnel.origins||[]).filter(s=>s.stage==='intake').map(
      s=>(labels[s.origin]||s.origin)+' '+s.items+(s.cached?'（复用 '+s.cached+'）':''));
    if (parts.length) funnelCard.append(note('初评来源 · '+parts.join(' · ')));
  }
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
  return box('relay-stack',metrics,funnelCard,...(data.compression?[compressionCard(data)]:[]),
    box('relay-columns',setup,box('relay-stack',test,deliveries(data,3))),jobs(data));
}

function sourceEditor(data,gid,s) {
  const d = modal('采集授权');
  d.body.append(node('strong',groupLabel(data,gid)),
    note(scope),note('持续收集新素材，历史需手动补拉。最多暂存 72 小时。采集不改变群聊授权，也不会自动启用转发。'));
  const consent = check(d.body,'我已告知群成员采集及跨群使用范围，并取得授权');
  d.body.append(node('strong','模型授权（可选）'),note('不勾选时仅在本地采集。文字筛选只用已打包的聊天记录。变更授权或暂停会停用相关规则。'));
  const text = check(d.body,'允许向 Qwen 与 GPT 发送文字进行筛选',s?.models);
  d.body.append(note(textNotice));
  const redact = s ? null : check(d.body,'向 Qwen 发送前脱敏（默认原文）');
  if (s) d.body.append(note('本来源 Qwen 文字 · '+(s.redact_text?'脱敏':'原文')+'。可在来源群列表单独切换。'));
  const images = check(d.body,'允许向 Qwen 与 GPT 发送图片进行筛选',s?.images);
  text.onchange = () => {
    images.disabled = !text.checked;
    if (redact) redact.disabled = !text.checked;
    if (!text.checked) images.checked = false;
  };
  text.onchange();
  d.body.append(note('图片可能包含可识别的昵称、头像和水印，无法保证自动去除。'),
    node('strong','素材库自动评分'),note(autoReview),note(reviewPolicy),note(reviewScope));
  const save = d.action(s?.enabled?'保存授权':'确认开启', () => data.act('source',{
    ...(!s && text.checked ? {redact_text:redact.checked} : {}),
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
  panel.append(note(textNotice));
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
      if (s) extra.push('Qwen 文字 · '+(s.redact_text?'脱敏':'原文'));
      src.append(note(extra.join('　')));
      if (s?.report) src.append(note(s.report));
      const buttons = actions();
      if (s && group?.joined) {
        const label = 'Qwen 改用'+(s.redact_text?'原文':'脱敏');
        buttons.append(button(label,() => confirmAction(label,'仅切换「'+title+'」的 Qwen 文字设置。'+textNotice,
          '确认切换',d => data.act('source_text',{gid,rev:s.rev,text_rev:s.text_rev??0,
            redact_text:!s.redact_text,confirmed:true},d))));
      }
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

export { overview, sources };
