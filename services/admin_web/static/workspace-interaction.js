"use strict";
window.KurisuInteraction = (() => {
  const U = window.KurisuUI;
  const labels = {active:'已生效', pending:'待审核', rejected:'已驳回', revoked:'已撤销'};
  const sources = {member:'成员建议', owner:'主人设置', self:'本人更正'};

  function pages(card, total, start, limit, change) {
    if (total <= limit && !start) return;
    const box = U.node('div', undefined, 'control-actions');
    box.append(U.button('上一页', () => change(Math.max(0, start-limit)), {disabled: !start}),
      U.node('span', '共 '+total+' 条', 'muted'),
      U.button('下一页', () => change(start+limit), {disabled: start+limit >= total}));
    card.append(box);
  }

  async function render(root, data, route, token) {
    const gid = route.group, path = 'groups/'+gid+'/interaction';
    const view = U.node('section');
    root.append(view);
    let offset = 0, relationOffset = 0, sequence = 0;
    async function save(url, values, message) {
      await U.api(path+url, values);
      if (!U.live(token)) return;
      U.notice(message);
      await load();
    }
    async function load() {
      const seq = ++sequence;
      const result = await U.api(path+'?offset='+offset+'&relation_offset='+relationOffset);
      if (!U.live(token) || seq !== sequence || result.group_id !== gid) return;
      const {feedback, relations, controls, learning, page_size:size} = result;
      const settings = U.card('互动与反馈', '仅应用于 '+data.group.name+'。');
      const toggle = key => enabled => save('/switch', {key,enabled}, '本群设置已更新。');
      settings.append(U.toggle('学习群友互动习惯',controls.relations,toggle('relations'),
        learning ? '仅记录双方均允许学习的直接互动，关闭后暂停记录和使用。'
          : '本群画像或自动学习已关闭，当前不会学习和使用互动习惯。'),
        U.toggle('接受并使用反馈',controls.feedback,toggle('feedback'),
          '仅识别引用本群机器人回执的预设反馈。关闭后暂停应用已有规则，仍可撤销。'));
      const review = U.card('反馈审批', '主人设置及本人对自己回复的更正直接生效。成员的其他建议需要审核。');
      if (!feedback.length) U.empty(review, '本群暂无反馈。');
      for (const item of feedback) {
        const row = U.row(item.label+(item.asset?' · 图片 #'+item.asset:''),
          item.scope+' · '+sources[item.authority]+' · QQ '+item.actor+' · '+U.stamp(item.at));
        const enabled = item.status === 'active' && controls.feedback;
        const title = item.status === 'active' && !enabled ? '已暂停' : labels[item.status];
        row.main.append(U.badge(title, enabled, item.status === 'pending'));
        const decide = action => () => save('/feedback/'+item.id,{action}, '反馈状态已更新。');
        if (item.status === 'pending') {
          row.actions.append(U.button('批准',decide('approve'),{primary:true,disabled:!controls.feedback}),
            U.button('驳回',decide('reject')));
        } else if (item.status === 'active') {
          row.actions.append(U.button('撤销',decide('revoke'),{danger:true}));
        }
        review.append(row.element);
      }
      pages(review,result.total,offset,size,start=>{offset=start;return load();});
      const habits = U.card('直接互动习惯',
        '同一类互动满 3 次且跨 2 个自然日才显示。每 30 天参考权重减半，90 天前的记录过期。仅供措辞参考。');
      if (!relations.length) U.empty(habits, controls.relations && learning
        ? '暂无达到条件的互动记录。' : '当前未使用互动习惯。');
      for (const item of relations) {
        const row = U.row(item.label, 'QQ '+item.first+' 与 QQ '+item.second+' · '+item.n+' 次 · '
          +item.days+' 天 · 最近一次 '+U.stamp(item.last_at));
        row.actions.append(U.badge('权重 '+Math.round(item.weight*100)+'%',item.weight === 1));
        habits.append(row.element);
      }
      pages(habits,result.relation_total,relationOffset,size,start=>{relationOffset=start;return load();});
      view.replaceChildren(settings,review,habits);
    }
    await load();
  }
  return {render};
})();
