import {
  actions, badge, box, button, card, check, confirmAction, field, groupLabel, head, intakeModels, models,
  node, note, outboundModels, primary, select, signalLabels, stamp
} from './shared.js';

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
  const origins = {live:'实时', history:'历史', manual:'人工重评', mixed:'混合批次'};
  if (quota.by_origin?.length) {
    usageCard.append(node('strong','今日模型调用来源'));
    for (const r of quota.by_origin) {
      usageCard.append(note([(models[r.model]||r.model), origins[r.origin]||r.origin, r.requests+' 次请求',
        r.failures+' 次失败', r.hits+' 条缓存命中', (r.input_tokens||0)+' / '+(r.output_tokens||0)+' tokens'].join(' · ')));
    }
    usageCard.append(note('来源明细从升级后开始统计。缓存复用不计入模型请求。'));
  }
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
  if (prefs.total) panel.append(note('最近 '+prefs.total+' 条反馈中，'+(prefs.with_category||0)+' 条有分类，'+(prefs.with_intake_score||0)+' 条已关联初评分数。'));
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

export {
  comparePanel as compare, modelsPanel as models, preferencesPanel as preferences
};
