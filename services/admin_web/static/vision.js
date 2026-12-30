"use strict";
window.KurisuVision = (() => {
  const U = window.KurisuUI;
  const modes = {none:'未选图', direct:'直接选图', tool:'工具选图', quote:'引用消息', current:'当前消息', focus:'视觉焦点'};
  const reasons = {
    ok:'已送入模型', no_candidates:'无候选图', not_requested:'未请求读取', no_match:'未匹配图片',
    disabled:'功能未开启', expired:'图片已过期', unavailable:'图片不可用', invalid:'选择无效',
    limit:'达到上限', timeout:'读取超时', failed:'读取失败', partial:'部分读取失败',
    blocked:'权限受限', cancelled:'已取消', other:'其他原因'
  };
  const ms = n => n == null ? '—' : Math.round(n) + ' ms';
  const rate = (n, total) => total ? (100*n/total).toFixed(1)+'%' : '—';
  const number = n => n == null ? '—' : n.toLocaleString('zh-CN');

  function metrics(items) {
    const grid = U.node('dl', undefined, 'vision-metrics');
    for (const [title, value, note] of items) {
      const cell = U.node('div');
      cell.append(U.node('dt', title), U.node('dd', value));
      if (note) cell.append(U.node('small', note));
      grid.append(cell);
    }
    return grid;
  }

  function report({summary:s, reasons:counts, recent}, names) {
    const panel = U.card('读取概况');
    if (!s.total) {
      U.empty(panel, '当前范围暂无图片理解记录。可切换时段或会话查看。');
      return [panel];
    }
    panel.append(metrics([
      ['相关对话',number(s.total)+' 轮',s.with_images+' 轮送入图片'],
      ['送入模型',number(s.sent)+' 张','候选 '+s.candidates+' 张 · 选中 '+s.requested+' 张'],
      ['缓存命中率',rate(s.cache_hits,s.requested),s.cache_hits+' / '+s.requested+' 张'],
      ['平均读取耗时',ms(s.avg_ms),'含读取失败的轮次']
    ]));
    panel.append(metrics([
      ['引用关联',s.quoted+' 轮'], ['视觉焦点命中',s.focus+' 轮'],
      ['工具调用 / 其中取图',s.lookups+' / '+s.calls], ['模型调用',number(s.model_calls)],
      ['额外模型调用',number(s.extra_calls)], ['读取失败',s.failed+' 张'],
      ['读取成功率',rate(s.sent,s.requested),'实际送入 / 请求读取'],
      ['多轮取图',number(s.multiple_reads)+' 轮','包括换图和补图']
    ]));
    const issues = Object.entries(counts);
    if (issues.length) {
      const list = U.node('div', undefined, 'vision-reasons');
      list.append(U.node('strong','跳过与失败'));
      for (const [code,n] of issues) list.append(U.badge(reasons[code]+' · '+n+' 轮',false,true));
      panel.append(list);
    }
    const traces = U.card('单次追踪','按北京时间倒序显示最近 '+recent.length+' 轮。展开可查看来源、命中和调用明细。');
    for (const r of recent) {
      const item = U.node('details',undefined,'vision-trace');
      const header = U.node('summary');
      const scope = r.group ? (names.get(r.group) || '群 '+r.group) : '主人私聊';
      const source = U.node('span',scope + (r.auto_reply ? ' · 主动接话' : ''));
      source.append(U.node('small',U.stamp(r.at)));
      const result = U.node('span');
      result.append(U.badge(reasons[r.reason],r.reason==='ok',r.reason!=='ok'));
      header.append(source, result, U.node('span','候选 '+r.candidates+' · 送入 '+r.sent),U.node('span',ms(r.elapsed_ms)));
      item.append(header,metrics([
        ['图片来源',modes[r.mode]],['引用关联图片',r.quote+' 张'],['视觉焦点',r.focus?'命中':'未命中'],
        ['选中 / 送入模型',r.requested+' / '+r.sent+' 张'],['缓存命中',r.requested?r.cache_hits+' / '+r.requested+' 张':'—'],
        ['读取失败',r.failed+' 张'], ['图片工具调用',r.lookups], ['其中取图',r.calls],
        ['模型调用',number(r.model_calls)],['额外模型调用',r.extra_calls],['图片读取耗时',ms(r.elapsed_ms)],
        ['处理结果',reasons[r.reason]]
      ]));
      traces.append(item);
    }
    return [panel,traces];
  }

  async function render(root, token) {
    const names = new Map(U.state.directory.items.filter(g=>g.allowed).map(g=>[g.id,g.name]));
    const filters = U.node('div',undefined,'vision-filters');
    const timeRange = U.node('div');
    const scene = U.select(filters,'会话范围','scene',[
      ['all','全部会话'],['group','群聊'],['private','主人私聊'],['auto','主动接话']
    ]);
    const group = U.select(filters,'筛选群聊','group',[
      ['','全部授权群'], ...Array.from(names,([id,name])=>[id,name+' · '+id])
    ]);
    const status = U.node('p','','muted');
    status.setAttribute('role','status');
    const body = U.node('div');
    const controls = U.card();
    controls.classList.add('vision-controls');
    filters.prepend(timeRange);
    filters.append(U.button('刷新统计',()=>load()));
    controls.append(filters,status);
    root.append(controls,body);
    let days = 1, generation = 0;
    async function load() {
      const request = ++generation;
      timeRange.replaceChildren(U.segments('统计时段',[[1,'24 小时'],[7,'7 天']],days, value=>{
        days = value;
        return load();
      }));
      group.parentElement.hidden = scene.value==='private' || scene.value==='all';
      const query = new URLSearchParams({days,scene:scene.value});
      if (!group.parentElement.hidden && group.value) query.set('group',group.value);
      status.textContent = '正在读取图片统计…';
      body.replaceChildren();
      try {
        const data = await U.api('vision?'+query);
        if (!U.live(token) || request!==generation) return;
        status.textContent = '更新于 '+U.stamp(data.end)+' · 仅保留 7 天指标，无消息正文、图片或媒体链接。未上报的模型调用显示为 —。';
        body.replaceChildren(...report(data,names));
      } catch (error) {
        if (U.live(token) && request===generation) status.textContent = error.message+' 请刷新统计。';
      }
    }
    scene.onchange = group.onchange = load;
    await load();
  }
  return {render};
})();
