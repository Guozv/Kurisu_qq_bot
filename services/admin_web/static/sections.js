"use strict";
// The route can only select fixed assets. Never turn a hash or a query into a script URL.
window.KurisuSections = (() => {
  const links={home:'今日概览',inventory:'全部任务',goals:'长期目标',jobs:'任务中心',pending:'待我确认',query:'网页查询',patrol:'巡查中心',calendar:'定时任务',events:'事件记录',sites:'网站与账号',history:'执行记录',notifications:'通知中心',monitor:'定时与监控',reports:'研究报告',usage:'模型用量',perf:'性能分析',network:'网络健康',tools:'工具与权限'};
  const shared = {
    reasoning: ['workspace-reasoning'], runtime: ['workspace-runtime'],
    stickers: ['sticker-notes.css','sticker-notes'],
  };
  const group = {
    ...shared, member: ['profiles'], subscriptions: ['workspace-global'], settings: ['workspace-hybrid','xhs.css','xhs'], tasks: ['workspace-global'],
    interaction: ['workspace-interaction'], memories: ['workspace-memories'], quiz: ['quiz.css','quiz'],
  };
  const global = {
    ...shared, models: ['workspace-hybrid'], connections: ['xhs.css','xhs','connections'],
    devices: ['devices.css','devices'], quality: ['quality-trends','workspace-quality'],
    gemini: ['gemini-mail'], projects: ['workspace-project-hub'], documents: ['workspace-documents'],
    'private-memory': ['workspace-private-memory'], mail: ['workspace-digest'], briefing: ['workspace-digest'],
    vision: ['vision.css','vision'],
  };
  const patrol = ['patrol.css','patrol'];
  const goals = ['goals.css','goals'];
  const agent = {
    home: ['workspace-project-hub'], tools: ['workspace-owner-tools'], sites: ['site-reader.css','site-reader'],
    goals, events: goals, pending: goals, network: ['stability'], query: patrol, calendar: patrol,
    history: patrol, patrol, notifications: [...patrol,'stability'],
  };
  const loaded = new Map();
  function asset(key) {
    if (loaded.has(key)) return loaded.get(key);
    const css = key.endsWith('.css');
    const url = '/static/' + key + (css ? '' : '.js') + '?v=614';
    const promise = new Promise((resolve, reject) => {
      const item = document.createElement(css ? 'link' : 'script');
      if (css) {
        item.rel = 'stylesheet';
        item.href = url;
      } else {
        item.async = false;
        item.src = url;
      }
      item.onload = resolve;
      item.onerror = () => {
        item.remove();
        loaded.delete(key);
        reject(new Error('页面组件加载失败，请点击重新读取。'));
      };
      document.head.append(item);
    });
    loaded.set(key, promise);
    return promise;
  }
  const lookup = (map, key) => Object.hasOwn(map,key) ? map[key] : [];
  async function load(route) {
    let assets = [];
    if (route.kind === 'group') {
      assets = ['workspace-groups', ...lookup(group,route.tab)];
      if (route.tab === 'stickers') assets.push('workspace-global');
    } else if (route.kind === 'global') {
      assets = ['workspace-global', ...lookup(global,route.tab)];
      if (route.tab === 'agent') {
        assets.push('workspace-agent');
        const page = Object.hasOwn(links,route.page) ? route.page : 'home';
        assets.push(...lookup(agent,page));
      }
    } else if (route.kind === 'relay') {
      assets = ['relay.css'];
    }
    await Promise.all(assets.map(asset));
  }
  return {load, links};
})();
