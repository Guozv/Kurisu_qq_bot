"use strict";
window.KurisuRelay = (() => {
  const U = window.KurisuUI;
  const {node, button, api, live} = U;
  // Navigation reads pages synchronously. Load the selected view alongside its data.
  const routes = [
    ['', '概览', () => import('./relay/overview.js')],
    ['sources', '来源群', () => import('./relay/overview.js')],
    ['library', '素材库', () => import('./relay/library.js')],
    ['reassessment', '评分对比', () => import('./relay/reassessment.js')],
    ['review', '待审核', () => import('./relay/library.js')],
    ['rules', '转发规则', () => import('./relay/rules.js')],
    ['models', '模型与额度', () => import('./relay/models.js')],
    ['preferences', '审美偏好', () => import('./relay/models.js')],
    ['compare', '模型对照', () => import('./relay/models.js')],
    ['queue', '处理队列', () => import('./relay/queue.js')],
    ['deliveries', '投递记录', () => import('./relay/records.js')],
    ['picks', 'AI 精选', () => import('./relay/rules.js')],
    ['blind', '模型盲测', () => import('./relay/blind.js')]
  ];
  const pages = routes.map(([key, label]) => [key, label]);
  const href = key => '#groups/relay' + (key ? '/' + key : '');

  async function render(target,page,token) {
    const [key, label, load] = routes.find(([id]) => id === page) || routes[0];
    U.heading('搬屎中心','跨群转发 · '+label,button('刷新状态',U.render));
    const [data, view] = await Promise.all([api('relay'), load()]);
    if (!live(token)) return;
    data.token = token;
    data.post = (action,params,operation_id=crypto.randomUUID()) => api('relay/'+action,{...params,operation_id});
    data.act = async (action,params,d,operationId) => {
      data.pending = true;
      let result;
      try { result = await data.post(action,params,operationId); }
      finally { data.pending = false; }
      if (!live(token)) return;
      if (d) d.element.close();
      showMessage('workspace-error','');
      U.notice(result.message);
      await (data.reload || U.render)();
    };
    const content = await view[key || 'overview'](data);
    if (!live(token)) return;
    const root = node('div', undefined, 'relay');
    root.append(content);
    target.replaceChildren(root);
    if (key==='blind' || key==='deliveries' || key==='queue') watch(data,key,root,view);
  }

  function watch(data,page,root,view) {
    const canPoll = () => live(data.token) && !data.pending && !document.hidden && !document.querySelector('dialog[open]');
    function schedule() {
      const needed = page==='queue'
        ? true
        : page==='blind'
          ? data.blind.running || data.jobs.some(j => ['queued','running'].includes(j.status))
          : data.deliveries.some(d => ['pending','sending'].includes(d.status));
      if (!live(data.token) || !needed) return;
      const timer = setTimeout(async () => {
        U.state.timers.delete(timer);
        if (!canPoll()) return schedule();
        try {
          if (page==='queue') {
            if (data.refreshQueue) await data.refreshQueue();
            if (live(data.token)) schedule();
            return;
          }
          const next = await api('relay');
          if (!canPoll()) return schedule();
          if (page==='blind') {
            view.refreshBlind(root,data,next);
          } else {
            Object.assign(data,next);
            root.replaceChildren(view.deliveries(data));
          }
          schedule();
        } catch (e) {
          if (live(data.token)) U.notice('自动刷新已停止。'+e.message,true);
        }
      },5000);
      U.state.timers.add(timer);
    }
    schedule();
  }
  return {render,pages,href};
})();
