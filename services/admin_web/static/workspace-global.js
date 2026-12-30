"use strict";
window.KurisuGlobalWorkspace = (() => {
  const U = window.KurisuUI;
  const backendOptions = [['deepseek', 'DeepSeek'], ['gpt', 'GPT']];
  const scopeName = group => group === '0' ? '主人私聊' : (U.state.directory.items.find(g => g.id === group)?.name || '所选群');
  const targets = () => [['0', '主人私聊'], ...U.state.directory.items.filter(g => g.allowed).map(g => [g.id, g.name])];
  const check = (form, label, value = false) => {
    const wrap = U.node('label', undefined, 'inline-check'), input = U.node('input');
    input.type = 'checkbox'; input.checked = value; wrap.append(input, U.node('span', label)); form.append(wrap); return input;
  };
  function submitForm(form, title, callback, error) {
    const button = U.node('button', title, 'button button-primary'); button.type = 'submit'; form.append(button);
    form.onsubmit = async event => {
      event.preventDefault(); if (button.disabled) return; button.disabled = true;
      try { if (error) error.textContent = ''; await callback(); }
      catch (e) { if (error) error.textContent = e.message; else U.notice(e.message, true); }
      finally { button.disabled = false; }
    };
    return button;
  }
  async function render(data, route, token) {
    const root = U.el('workspace-content'); root.replaceChildren();
    switch (route.tab) {
      case 'connections':
        if(window.KurisuConnections)await window.KurisuConnections.render(root,()=>U.live(token));
        else window.KurisuShell.connections(root);
        break;
      case 'devices':
        if(window.KurisuDevices)await window.KurisuDevices.render(root,()=>U.live(token));
        else root.append(U.card('设备管理','退出当前设备请点击右上角「退出登录」。'));
        break;
      case 'gemini': await window.KurisuGeminiMail(root); break;
      case 'settings': settings(data, root); break;
      case 'quality': await window.KurisuQuality.render(root,data,route,token); break;
      case 'agent': await window.KurisuAgent.render(root,data,route,token); break;
      case 'projects': await window.KurisuProjectHub.render(root,route,token); break;
      case 'documents': await window.KurisuDocuments.render(root,route,token); break;
      case 'private-memory': await window.KurisuPrivateMemory.render(root,data,route,token); break;
      case 'mail':
      case 'briefing': await window.KurisuDigest.render(root,data,route,token); break;
      case 'reasoning': await window.KurisuReasoning.render(root,data,route,token); break;
      case 'vision': await window.KurisuVision.render(root, token); break;
      case 'runtime': await window.KurisuRuntime.render(root, data, route, token); break;
      case 'models': models(data, root, token); break;
      case 'reminders': await reminders(root, token); break;
      case 'tasks': await tasks('0', root, token); break;
      case 'tools': await toolsPage(root, token); break;
      case 'daily': daily(data, root); break;
      case 'stickers': await stickers(null, root, token); break;
      case 'blacklist': blacklist(data, root); break;
      case 'activity': await activity(root, token); break;
      case 'accounts': await accounts(root); break;
      case 'status': U.mountExisting('console-overview'); await refreshStatus(); break;
    }
  }
  function settings(data, root) {
    if(data.bot_management){
      const bot=U.card('主人自然语言管理');
      bot.append(U.toggle('用自然语言管理机器人', data.bot_management.enabled, async enabled=>{
        await U.api('bot-management',{enabled,revision:data.bot_management.revision});
        await U.reload();
      },'仅限主人私聊和群内明确 @。在群里只能管理当前群。关闭后仍可使用原命令。'));
      root.append(bot);
    }
    root.append(U.node('p', '总开关影响全部群。单群接话、画像和订阅请到对应群里设置。', 'scope-notice'));
    const sections = [
      ['聊天与理解', ['chat', 'gpt', 'web', 'autoreply', 'refine', 'websearch', 'linkreader', 'imagesearch', 'multimodal']],
      ['画像与表情', ['group_profiles', 'group_profile_learning', 'sticker', 'blacklist']],
      ['订阅与个人助手', ['aidaily', 'tibo', 'steam', 'cs', 'hltv', 'gmail', 'ddl']],
      ['下载与其他服务', ['bili', 'pixiv', 'hustrun', 'gptlang', 'example']],
    ];
    const grid = U.node('div', undefined, 'workspace-grid');
    for (const [title, ids] of sections) {
      const c = U.card(title);
      for (const id of ids) {
        const f = data.features.find(f => f.id === id); if (!f) continue;
        if (id === 'hustrun') { c.append(U.link('管理校园跑总开关与账户', '#global/accounts')); continue; }
        c.append(U.toggle(f.name, f.enabled, enabled => U.job('feature', {feature: id, enabled}, {label: f.name})));
      }
      grid.append(c);
    }
    root.append(grid);
  }
  function models(data, root, token) {
    window.KurisuHybrid.render(root, data.hybrid);
    const reasoning=U.card('推理强度与等待时间','这里的档位只作用于原有模式。智能分级请前往「推理分级」，最长等待 300 秒。'),form=U.node('form',undefined,'workspace-form');
    const levels=[['provider_default','模型默认'],['low','低'],['medium','中'],['high','高'],['xhigh','很高'],['max','最高（max）']];
    const direct=U.select(form,'私聊与明确提问','direct',levels,data.reasoning.direct),automatic=U.select(form,'主动接话','automatic',levels,data.reasoning.automatic);
    const seconds=U.field(form,'直接对话最长处理时间（秒，含排队）','seconds',data.reasoning.seconds,'number');seconds.min=60;seconds.max=300;
    submitForm(form,'保存推理设置',()=>U.job('ui.model.reasoning',{direct:direct.value,automatic:automatic.value,seconds:Number(seconds.value)},{label:'保存推理设置'}));reasoning.append(form);root.append(reasoning);

    const c = U.card('默认聊天后端', '主人私聊中的提问、闲聊、看图和委托都由个人助手处理。这里可以选择助手使用的模型。助手不可用时会提示原因。');
    c.append(U.segments('全局默认', backendOptions, data.backend.default, backend => U.job('ui.model.backend', {scope: 'global', backend}, {label: '更新全局后端'})));
    c.append(U.segments('主人私聊', [['default', '跟随全局'], ...backendOptions], data.backend.private, backend => U.job('ui.model.backend', {scope: 'private', backend}, {label: '更新私聊后端'})));
    c.append(U.button('清空主人私聊记忆', () => U.job('ui.private.reset', {}, {label: '清空私聊记忆', confirm: '清空主人私聊的聊天记忆与图片缓存？群聊不受影响。'}), {danger: true})); root.append(c);
    const gpt = U.card('GPT 模型', '这里选择的具体模型供所有使用 GPT 后端的群和主人私聊共用。');
    const catalog = data.models.items || {};
    gpt.append(U.node('p', data.models.error || ('最近读取：' + U.stamp(data.models.at)), 'directory-state'), U.button('刷新可用模型', () => U.refreshDirectory('models', null, true)));
    for (const model of catalog.models || []) {
      const row = U.row(model.name, model.id); const current = catalog.selected === model.id;
      row.actions.append(current ? U.badge('正在使用', true) : U.button('使用这个模型', () => U.job('ui.model.select', {model: model.id}, {label: '切换 GPT 模型'}), {disabled: !catalog.connected})); gpt.append(row.element);
    }
    if (!catalog.models?.length) U.empty(gpt, '尚无可用模型列表。连接 ChatGPT 账号后刷新目录。');
    root.append(gpt);
    if (data.models.stale && Date.now() / 1000 - (data.models.attempted_at || 0) > 30) U.quietRefresh('models', null, token);
    if (data.web.items?.blocked) {
      const blocked = U.card('ChatGPT 网页桥接', '使用 GPT 专用线路期间，网页桥接不可用。');
      blocked.append(U.link('查看网络健康', '#global/agent/network'));
      root.append(blocked);
      return;
    }
    const web = U.card('ChatGPT 网页桥接', '管理独立的网页会话，查看已有请求结果。启用后，主人私聊仍由个人助手处理，消息不会转发到网页。');
    const webState = data.web.items || {};
    web.append(U.toggle('启用网页桥接', Boolean(webState.enabled), enabled => U.job('ui.web.enabled', {enabled}, {label: '更新网页桥接'})));
    web.append(U.node('p', data.web.error || webStatus(webState.status), 'directory-state'));
    if (/^https:\/\/chatgpt\.com\//.test(webState.conversation_url || '')) { const a = U.node('a', '打开当前会话'); a.href = webState.conversation_url; a.target = '_blank'; a.rel = 'noopener noreferrer'; web.append(a); }
    const controls = U.node('div', undefined, 'control-actions');
    controls.append(U.button('刷新桥接状态', () => U.job('ui.web.status', {}, {label: '查询网页桥接状态'})), U.button('新建网页会话', () => U.job('ui.web.new', {}, {label: '新建网页会话', confirm: '新建独立的 ChatGPT 网页会话？个人助手的私聊记录会保留。'})), U.button('绑定现有会话', () => {
      const d = U.dialog('绑定 ChatGPT 会话'), form = U.node('form', undefined, 'workspace-form');
      const url = U.field(form, 'ChatGPT 会话链接', 'url', '', 'url'); url.required = true;
      submitForm(form, '绑定此会话', async () => { await U.job('ui.web.bind', {url: url.value.trim()}, {label: '绑定网页会话', refresh: false}); d.element.close(); await U.reload(); }, d.error); d.body.append(form);
    })); web.append(controls);
    for (const item of data.web_requests || []) {
      const row = U.row('网页请求 · ' + U.stamp(item.at), webStatus(item.status));
      row.actions.append(U.button('查看结果', async () => { const result = await U.job('ui.web.result', {request: item.id}, {label: '查询网页结果', refresh: false}); if (result) preview(result.data, web); })); web.append(row.element);
    }
    root.append(web);
  }
  function webStatus(value) { return ({ready: '桥接就绪', bound: '已绑定会话', new: '已建立新会话', completed: '已完成', uncertain: '结果待确认', busy: '正在处理上一条消息', error: '请求未完成', login_required: '请在服务器浏览器登录 ChatGPT', verification_required: '请在服务器浏览器完成人工验证', queued: '等待处理', running: '正在生成', unavailable: '桥接暂不可用', disabled: '已关闭'})[value] || '点击刷新，读取当前桥接状态。'; }
  async function tasks(group, root, token) {
    const c = U.card(group === '0' ? '主人的下载任务' : '当前群的下载任务', '任务完成后发往所属会话。取消、重发只操作这一行的任务。');
    const toolbar = U.node('div', undefined, 'workspace-toolbar'), search = U.node('input', undefined, 'workspace-input');
    search.type = 'search'; search.placeholder = '搜索任务标题'; search.setAttribute('aria-label', '搜索任务标题');
    const provider = U.select(toolbar, '来源', 'provider', [['', '全部来源'], ['bili', 'B站'], ['pixiv', 'Pixiv']]);
    const status = U.select(toolbar, '状态', 'state', [['', '全部状态'], ['active', '进行中'], ['failed', '失败'], ['sent', '已完成'], ['cancelled', '已取消'], ['uncertain', '待确认']]);
    toolbar.prepend(search); toolbar.append(U.button('新建下载任务', () => taskDialog(group)), U.button('刷新任务', () => load())); c.append(toolbar);
    const list = U.node('div'), pages = U.node('div', undefined, 'control-actions'); c.append(list, pages); root.append(c);
    let offset = 0, seq = 0, timer;
    async function load() {
      const mine = ++seq; const data = await U.api('tasks?group=' + group + '&query=' + encodeURIComponent(search.value.trim()) + '&provider=' + provider.value + '&state=' + status.value + '&offset=' + offset);
      if (!U.live(token) || mine !== seq) return; list.replaceChildren(); pages.replaceChildren();
      for (const item of data.items) {
        const row = U.row(item.title, (item.provider === 'bili' ? 'B站' : 'Pixiv') + ' · ' + U.stamp(item.created_at));
        row.main.append(U.badge(item.label, item.state === 'sent', ['failed', 'uncertain'].includes(item.state)));
        if (item.error) row.main.append(U.node('p', '处理遇到问题，可在状态页查看服务情况。', 'muted'));
        if (item.can_cancel) row.actions.append(U.button('取消任务', () => U.job('ui.task.cancel', {group, provider: item.provider, task: item.id}, {label: '取消下载', confirm: '取消「' + item.title + '」的下载或待发送任务？'}), {danger: true}));
        if (item.can_resend) for (const [as_file, label] of [[false, '重发'], [true, '以文件重发']]) row.actions.append(U.button(label, () => U.job('ui.task.resend', {group, provider: item.provider, task: item.id, as_file}, {label, confirm: '将「' + item.title + '」' + (as_file ? '作为文件' : '') + '重新发送到「' + scopeName(group) + '」？'})));
        list.append(row.element);
      }
      if (!data.items.length) U.empty(list, '当前没有符合条件的下载任务。');
      if (offset) pages.append(U.button('上一页', () => { offset -= 50; return load(); }));
      pages.append(U.node('span', '共 ' + (data.total ?? data.items.length) + ' 项'));
      if (offset + 50 < data.total) pages.append(U.button('下一页', () => { offset += 50; return load(); }));
    }
    search.oninput = () => { clearTimeout(timer); offset = 0; timer = setTimeout(() => load().catch(e => U.notice(e.message, true)), 250); };
    provider.onchange = status.onchange = () => { offset = 0; load().catch(e => U.notice(e.message, true)); }; await load();
  }
  function taskDialog(group) {
    const d = U.dialog('新建下载 · ' + scopeName(group)), form = U.node('form', undefined, 'workspace-form');
    const provider = U.select(form, '下载来源', 'provider', [['bili', 'B站视频'], ['pixiv', 'Pixiv 插画'], ['novel', 'Pixiv 小说']]);
    const source = U.field(form, '作品链接或编号', 'source', '', 'text'); source.required = true;
    const extras = U.node('div', undefined, 'workspace-form'), page = U.field(extras, '页码（0 表示全部）', 'page', '0', 'number'); page.min = '0'; page.max = '1000';
    const original = check(extras, '下载原图'); extras.hidden = true; provider.onchange = () => { extras.hidden = provider.value !== 'pixiv'; }; form.append(extras);
    form.append(U.node('p', '完成后会发送到「' + scopeName(group) + '」。', 'scope-notice'));
    submitForm(form, '创建并发送到此目标', async () => {
      const params = {group, provider: provider.value === 'bili' ? 'bili' : 'pixiv', source: source.value.trim()};
      if (provider.value !== 'bili') Object.assign(params, {novel: provider.value === 'novel', page: Number(page.value), original: original.checked});
      const result = await U.job('ui.task.create', params, {label: '创建下载任务', refresh: false, confirm: '下载完成后发送到「' + scopeName(group) + '」？'});
      if (result) { d.element.close(); await U.reload(); }
    }, d.error); d.body.append(form);
  }
  async function reminders(root, token) {
    const c = U.card('私人提醒', '所有时间均为北京时间；提醒发送给主人。'); c.append(U.button('新增提醒', () => reminderDialog(), {primary: true}), U.button('刷新提醒', () => U.reload())); root.append(c);
    const data = await U.api('reminders'); if (!U.live(token)) return;
    for (const item of data.items) {
      const row = U.row(item.title, U.stamp(item.due_at) + '（北京时间）'); row.main.append(U.badge(item.state === 'active' ? '待完成' : '已完成', item.state !== 'active'));
      if (item.state === 'active') row.actions.append(U.button('编辑', () => reminderDialog(item)), U.button('标记完成', () => U.job('ui.reminder.complete', {reminder: item.id}, {label: '完成提醒'})));
      row.actions.append(U.button('删除', () => U.job('ui.reminder.delete', {reminder: item.id}, {label: '删除提醒', confirm: '删除提醒「' + item.title + '」？'}), {danger: true})); c.append(row.element);
    }
    if (!data.items.length) U.empty(c, '还没有私人提醒。');
  }
  function reminderDialog(item) {
    const d = U.dialog(item ? '编辑提醒' : '新增提醒'), form = U.node('form', undefined, 'workspace-form');
    const title = U.field(form, '提醒内容', 'title', item?.title || ''); title.required = true; title.maxLength = 200;
    const beijing = time => new Date(time * 1000 + 8 * 3600000).toISOString().slice(0, 16);
    const due = U.field(form, '截止时间（北京时间）', 'due', beijing(item?.due_at || Date.now() / 1000 + 86400), 'datetime-local'); due.required = true;
    const box = U.node('fieldset', undefined, 'offset-options'); box.append(U.node('legend', '提醒时机'));
    const offsets = [...new Set([10080, 4320, 1440, 60, 30, 10, 0, ...(item?.offsets || [])])].sort((a, b) => b - a), inputs = [];
    for (const value of offsets) { const label = value === 0 ? '到期时' : value >= 1440 && value % 1440 === 0 ? '提前 ' + value / 1440 + ' 天' : '提前 ' + value + ' 分钟'; inputs.push([value, check(box, label, (item?.offsets || [1440, 60, 0]).includes(value))]); } form.append(box);
    submitForm(form, '保存提醒', async () => {
      const params = {title: title.value.trim(), due: due.value, offsets: inputs.filter(([, input]) => input.checked).map(([value]) => value)};
      if (item) Object.assign(params, {reminder: item.id, revision: item.revision});
      await U.job('ui.reminder.save', params, {label: '保存提醒', refresh: false}); d.element.close(); await U.reload();
    }, d.error); d.body.append(form);
  }
  function queryField(form, field) {
    const {name, label, type, required, minimum, maximum} = field;
    let input;
    if (type === 'group') {
      const groups = targets().filter(([id]) => id !== '0');
      input = U.select(form, label, name, groups, U.state.lastGroup);
      if (!groups.length) form.append(U.node('p', '请先在群聊设置中授权一个群。', 'scope-notice'));
    } else if (type === 'select') {
      input = U.select(form, label, name, field.options, field.default);
    } else if (type === 'year') {
      const year = Number(new Intl.DateTimeFormat('en', {timeZone: 'Asia/Shanghai', year: 'numeric'}).format(new Date()));
      const years = Array.from({length: 12}, (_, i) => [String(year - i), String(year - i)]);
      input = U.select(form, label, name, years);
    } else if (type === 'integer') {
      input = U.field(form, label, name, field.default, 'number');
      input.step = '1';
      if (minimum != null) input.min = minimum;
      if (maximum != null) input.max = maximum;
    } else {
      input = U.field(form, label, name, field.default);
      input.maxLength = maximum || 2000;
    }
    input.required = required;
    return input;
  }
  async function toolsPage(root, token) {
    const {items} = await U.api('queries');
    if (!U.live(token)) return;
    const c = U.card('查询工具', '结果先在网页展示。可分享的结果需要另行选择目标并确认发送。');
    root.append(c);
    if (!items.length) { c.append(U.node('p', '当前没有可用的查询工具。')); return; }
    const form = U.node('form', undefined, 'workspace-form');
    const choices = items.map(item => [item.kind, item.enabled ? item.label : item.label + '（已关闭）']);
    const kind = U.select(form, '要查询的内容', 'kind', choices, items.find(item => item.enabled)?.kind);
    const fields = U.node('div', undefined, 'workspace-form');
    form.append(fields);
    let inputs = [];
    function fill() {
      fields.replaceChildren();
      c.querySelector('.workspace-preview')?.remove();
      const spec = items.find(item => item.kind === kind.value);
      inputs = spec.fields.map(field => [field, queryField(fields, field)]);
      submit.disabled = !spec.enabled || inputs.some(([field, input]) => field.type === 'group' && !input.value);
      if (!spec.enabled) fields.append(U.link('前往全局功能开启', '#global/settings'));
      if (spec.private) fields.append(U.node('p', '仅供主人查看，无法转发到 QQ。', 'scope-notice'));
    }
    kind.onchange = fill;
    fields.oninput = () => c.querySelector('.workspace-preview')?.remove();
    const submit = submitForm(form, '在网页查询', async () => {
      c.querySelector('.workspace-preview')?.remove();
      const params = {kind: kind.value};
      for (const [field, input] of inputs) {
        if (!input.value && !field.required) continue;
        params[field.name] = field.type === 'integer' ? Number(input.value) : input.value.trim();
      }
      const controls = [kind, ...inputs.map(([, input]) => input)];
      for (const control of controls) control.disabled = true;
      try { await queryResult(params, c); }
      finally { for (const control of controls) control.disabled = false; }
    });
    fill();
    c.append(form);
  }
  async function queryResult(params, parent) {
    const result = await U.job('ui.query', params, {label: '查询', refresh: false});
    if (result?.data && parent.isConnected) preview(result.data, parent);
  }
  function preview(data, parent) {
    parent.querySelector('.workspace-preview')?.remove(); const p = U.node('section', undefined, 'workspace-preview'); p.append(U.node('h3', '查询结果'));
    p.append(U.node('pre', data.text || '暂无文字结果。', 'preview-text'));
    if (data.has_image && data.artifact_id) { const img = U.node('img'); img.src = '/api/workspace/artifacts/' + encodeURIComponent(data.artifact_id) + '/image'; img.alt = '查询结果图片'; p.append(img); }
    if (data.artifact_id) p.append(U.button('选择目标并发送', () => sendDialog('ui.artifact.send', {artifact: data.artifact_id}), {primary: true})); parent.append(p);
  }
  function sendDialog(action, params, fixedGroup) {
    const d = U.dialog('发送到 QQ'), form = U.node('form', undefined, 'workspace-form');
    const options = fixedGroup == null ? targets() : [[fixedGroup, scopeName(fixedGroup)]], target = U.select(form, '接收目标', 'group', options, options[0][0]);
    form.append(U.node('p', '确认后将实际发送一条消息。', 'scope-notice'));
    submitForm(form, '确认发送', async () => { const result = await U.job(action, {...params, group: target.value}, {label: '发送消息', refresh: false, confirm: '发送到「' + scopeName(target.value) + '」？'}); if (result) d.element.close(); }, d.error); d.body.append(form);
  }
  function daily(data, root) {
    const c = U.card('AI 日报', '已生成的日报直接在这里阅读；补发按钮发送给主人私聊。');
    c.append(U.node('p', data.daily.day ? '日期：' + data.daily.day : '还没有生成日报。', 'directory-state'));
    if (data.daily.brief) c.append(U.node('pre', data.daily.brief, 'preview-text'));
    const messages = data.daily.forward?.nodes || data.daily.forward?.messages || [];
    if (messages.length) { const details = U.node('details'); details.append(U.node('summary', '查看详细日报')); for (const item of messages) { const text = typeof item === 'string' ? item : item.content || item.text || ''; if (typeof text === 'string') details.append(U.node('pre', text, 'preview-text')); } c.append(details); }
    c.append(U.button('把详细日报补发给主人', () => U.job('ui.daily.resend', {}, {label: '补发日报', confirm: '将已生成的详细日报补发到主人私聊？'}), {disabled: !data.daily.brief})); root.append(c);
    const tibo = U.card('Tibo 公告服务', '群订阅和“今天补发”位于各群的订阅页。'); tibo.append(U.node('p', '最近成功检查：' + U.stamp(data.tibo.last_success_at), 'directory-state'));
    tibo.append(U.button('立即检查全部订阅', () => U.job('ui.tibo.check', {}, {label: '检查 Tibo 公告', confirm: '立即检查新公告？符合条件的新公告会按当前订阅发送到所有已订阅群。'})));
    for(const item of data.tibo.announcements||[]){const row=U.row('近期公告','加入推送队列：'+U.stamp(item.queued_at)+'（北京时间）');row.main.append(U.node('pre',item.body,'preview-text'));const a=U.node('a','查看原推文');a.href='https://x.com/thsottiaux/status/'+encodeURIComponent(item.post_id);a.target='_blank';a.rel='noopener noreferrer';row.main.append(a);tibo.append(row.element);}root.append(tibo);
  }
  async function stickers(group, root, token) {
    const c = U.card(group ? '本群可用表情' : '表情库', group ? '包含本群和共享图片。修改共享图片的说明会影响所有使用该图片的群。' : '按作用范围筛选，点图片旁的按钮编辑说明、发送或删除。'); root.append(c);
    let selected = group;
    if (group == null) {
      const chooser = U.select(c, '查看范围', 'sticker_scope', [['all', '全部可管理图片'], ['0', '共享与主人私聊'], ...targets().filter(([id]) => id !== '0')], 'all');
      chooser.onchange = async () => { if (!window.KurisuStickers.canLeave()) { chooser.value = selected ?? 'all'; return; } selected = chooser.value === 'all' ? null : chooser.value; await mount(); };
      const data = await U.api('global'); if (!U.live(token)) return;
      c.append(U.toggle('静默收集群内新表情', data.sticker_collection, enabled => U.job('ui.sticker.collection', {enabled}, {label: '更新表情收集'}), '只影响之后的新图片，已保存的图片继续保留。'));
    }
    c.append(U.button('上传新图片', () => stickerUpload(group || '0', group == null), {primary: true}));
    const library = U.node('div'); c.append(library);
    async function mount() {
      library.replaceChildren();
      const catalog = {group_names: Object.fromEntries(U.state.directory.items.map(g => [g.id, g.name])), actions: [{id: 'sticker.delete', danger: true}]};
      await window.KurisuStickers.mount(library, catalog, async (_action, params) => {
        const result = await U.job('ui.sticker.delete', {sticker: String(params.job), group: String(params.group || '0')}, {label: '删除表情', refresh: false, confirm: '删除这张图片及其说明？共享图片删除后所有群都无法再使用。'}); return result;
      }, {group: selected, send: item => { const fixed = group || item.group_id || (item.shared ? null : '0'); sendDialog('ui.sticker.send', {sticker: String(item.id)}, fixed); }});
    }
    await mount();
  }
  function stickerUpload(group, allowShared) {
    const d = U.dialog('上传表情图片'), form = U.node('form', undefined, 'workspace-form');
    const file = U.field(form, '选择图片（不超过 4 MiB）', 'image', '', 'file'); file.accept = 'image/png,image/jpeg,image/gif,image/webp'; file.required = true;
    const name = U.field(form, '图片名称', 'name'); name.required = true; name.maxLength = 24;
    const destination = U.select(form, '存入哪里', 'scope', allowShared ? [['shared', '共享图片，所有群可用'], ...targets()] : [[group, scopeName(group)], ['shared', '共享图片，所有群可用']], allowShared ? 'shared' : group);
    submitForm(form, '保存图片', async () => {
      const image = file.files[0]; if (!image || image.size > 4 * 1024 * 1024) throw new Error('请选择不超过 4 MiB 的图片。');
      const asset = await (await request('/api/management/uploads', {method: 'POST', headers: {'Content-Type': image.type}, body: image})).json();
      await U.job('ui.sticker.upload', {asset: asset.id, name: name.value.trim(), group: destination.value === 'shared' ? '0' : destination.value, shared: destination.value === 'shared'}, {label: '保存表情图片', refresh: false}); d.element.close(); await U.reload();
    }, d.error); d.body.append(form);
  }
  function blacklist(data, root) {
    const c = U.card('全局与群内回复限制', '全局限制影响所有群；本群限制只影响所示群。');
    c.append(U.button('选择群成员加入全局黑名单', () => memberPicker('选择要限制的成员', async (member, group) => {
      await U.job('ui.blacklist.add', {group, user: member.id}, {label: '添加全局回复限制', confirm: '禁止机器人在所有群中回复「' + member.name + '」？'});
    })));
    for (const item of data.blacklist) {
      const row = U.row(item.name || 'QQ ' + item.user_id, item.group_id === '0' ? '所有群生效' : scopeName(item.group_id));
      row.actions.append(U.button('解除限制', () => U.job('ui.blacklist.remove', {group: item.group_id, user: item.user_id}, {label: '解除回复限制'}))); c.append(row.element);
    }
    if (!data.blacklist.length) U.empty(c, '没有被限制的成员。'); root.append(c);
  }
  async function memberPicker(title, callback) {
    const d = U.dialog(title), chooser = U.select(d.body, '所在群', 'group', targets().filter(([id]) => id !== '0'), U.state.lastGroup || targets().find(([id]) => id !== '0')?.[0]);
    const search = U.field(d.body, '搜索成员昵称', 'search', '', 'search'), list = U.node('div'), pages = U.node('div', undefined, 'control-actions');
    d.body.append(U.button('刷新这个群的成员', async () => { if (chooser.value) { await U.job('ui.refresh', {kind: 'members', group: chooser.value}, {label: '刷新成员', refresh: false}); await load(); } }), list, pages); let seq = 0, offset = 0, timer;
    async function load() {
      if (!chooser.value) { U.empty(list, '请先授权一个群。'); return; }
      const mine = ++seq, selected = chooser.value, data = await U.api('groups/' + selected + '/members?query=' + encodeURIComponent(search.value) + '&offset=' + offset);
      if (mine !== seq || !d.element.isConnected) return; list.replaceChildren(); pages.replaceChildren();
      for (const member of data.items) { const r = U.row(member.name, 'QQ ' + member.id); r.actions.append(U.button('选择此成员', async () => { await callback(member, selected); d.element.close(); })); list.append(r.element); }
      if (!data.items.length) U.empty(list, data.stale ? '请点击刷新成员目录。' : '没有匹配成员。');
      if (offset) pages.append(U.button('上一页', () => { offset -= 50; return load(); })); if (offset + 50 < data.total) pages.append(U.button('下一页', () => { offset += 50; return load(); }));
    }
    chooser.onchange = () => { offset = 0; load().catch(e => { d.error.textContent = e.message; }); };
    search.oninput = () => { clearTimeout(timer); offset = 0; timer = setTimeout(() => load().catch(e => { d.error.textContent = e.message; }), 250); }; await load();
  }
  async function accounts(root) {
    U.mountExisting('console-accounts');
    if (!U.el('sports-member-picker')) {
      const button = U.button('从群成员选择邀请对象', () => memberPicker('选择校园跑邀请对象', async member => { U.el('sports-qq').value = member.id; U.el('sports-label').value = member.name; })); button.id = 'sports-member-picker'; U.el('sports-invite-form').before(button);
      U.el('sports-invite-form').before(U.button('使用主人账号',()=>{U.el('sports-qq').value=U.state.global.owner_id;U.el('sports-label').value='主人本人';}));
    }
    await loadSportsAccounts();
  }
  async function activity(root, token) {
    const c = U.card('最近操作', '显示后台实际处理状态；结果待确认的操作不会自动重试。'); c.append(U.button('刷新记录', () => U.reload())); root.append(c);
    const data = await (await request('/api/management/jobs')).json(); if (!U.live(token)) return;
    const labels = {queued: '等待处理', running: '正在处理', done: '已完成', failed: '未完成', uncertain: '结果待确认'};
    const actions = {'feature':'功能总开关','ui.refresh':'刷新目录','ui.group.access':'群授权','ui.group.backend':'群聊天后端','ui.group.hybrid':'群辅助任务分流','ui.hybrid.enabled':'混合模式总开关','ui.hybrid.resume':'恢复分流','ui.hybrid.check':'辅助模型测试','ui.group.autoreply':'自动接话','ui.group.stickers':'群配图','ui.group.profiles':'群画像','ui.group.learning':'群画像学习','ui.group.subscription':'群订阅','ui.group.backfill':'Tibo 当日补发','ui.group.reset':'清空群记忆','ui.group.clear_profiles':'清空群画像','ui.member.setting':'成员设置','ui.cs.subscribe':'赛事关注','ui.cs.defaults':'默认赛事订阅','ui.task.create':'新建下载','ui.task.cancel':'取消下载','ui.task.resend':'重发下载','ui.reminder.save':'保存提醒','ui.reminder.complete':'完成提醒','ui.reminder.delete':'删除提醒','ui.model.backend':'聊天后端','ui.model.select':'选择 GPT 模型','ui.query':'网页查询','ui.artifact.send':'发送查询结果','ui.sticker.upload':'上传表情','ui.sticker.delete':'删除表情','ui.sticker.send':'发送表情','ui.daily.resend':'补发日报','ui.tibo.check':'检查 Tibo 公告'};
    for (const item of data.items) {
      const row = U.row((actions[item.action]||'管理操作')+' · '+(labels[item.state] || item.state), U.stamp(item.created_at)); row.main.append(U.node('pre', item.result || '后台处理中…', 'job-result'));
      if (item.data?.group_id && item.data.group_id !== '0') row.main.append(U.node('p', '目标群：' + scopeName(item.data.group_id), 'scope-notice'));
      if (item.data?.artifact_id) row.actions.append(U.button('查看查询结果', () => preview(item.data, c))); c.append(row.element);
    }
    if (!data.items.length) U.empty(c, '暂无操作记录。');
  }
  return {render, tasks, stickers, queryResult, memberPicker};
})();
