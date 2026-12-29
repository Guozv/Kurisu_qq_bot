"use strict";
window.KurisuQuiz = (() => {
  const {node, button, field, select, badge, card, empty, dialog, api, live, notice, state} = window.KurisuUI;
  const kinds = {choice:'单选题', number:'猜数字', time:'猜时刻', duration:'猜时长'};
  const states = {draft:'草稿', open:'进行中', closed:'待结算', settled:'已结算', cancelled:'已取消'};
  const events = {open:'开盘', closed:'封盘', settled:'结算', cancelled:'取消'};
  const delivery = {pending:'待发送', sending:'发送中', sent:'已发送', failed:'失败', uncertain:'送达未知', expired:'已过期', cancelled:'已取消'};
  const boards = {wealth:'财富榜', profit:'盈利榜', rate:'胜率榜', plays:'参与榜'};
  const box = (cls, ...items) => {
    const el = node('div', undefined, cls);
    el.append(...items);
    return el;
  };
  const note = text => node('p', text, 'quiz-note');
  const number = n => Number(n).toLocaleString('zh-CN');
  const signed = n => (n > 0 ? '+' : '') + number(n);
  const local = seconds => new Date(seconds * 1000 + 8 * 3600000).toISOString().slice(0,19);
  const stamp = seconds => local(seconds).replace('T',' ');
  const ref = q => ({id:q.id, version:q.version});
  const option = i => String.fromCharCode(65 + i);
  const answerText = (q, a) => q.kind === 'choice' ? a + ' · ' + q.options[a.charCodeAt(0)-65] : a + (q.unit || '');
  const delta = n => node('strong', signed(n), n > 0 ? 'quiz-win' : n < 0 ? 'quiz-loss' : '');

  function metrics(items) {
    const list = node('dl', undefined, 'quiz-metrics');
    for (const [label,value] of items) list.append(box('', node('dt',label), node('dd',value)));
    return list;
  }

  function choices(label, items, selected, onSelect) {
    const bar = box('quiz-choices');
    bar.setAttribute('role','group');
    bar.setAttribute('aria-label', label);
    for (const [key,title] of Object.entries(items)) {
      const b = button(title, () => onSelect(key));
      b.setAttribute('aria-pressed', String(key === selected));
      bar.append(b);
    }
    return bar;
  }

  function rules(q) {
    const parts = q.kind === 'choice' ? ['自定投入'] : ['最接近者赢', '每人 ' + number(q.fee) + ' 币'];
    if (q.kind === 'number') parts.push((q.precision ? '最多 ' + q.precision + ' 位小数' : '整数') + (q.unit ? '（' + q.unit + '）' : ''));
    if (q.kind === 'time') parts.push('基准日 ' + q.date);
    if (q.minimum || q.maximum) parts.push((q.minimum || '不限') + ' 至 ' + (q.maximum || '不限'));
    if (q.deadline && ['draft','open'].includes(q.status)) parts.push(stamp(q.deadline) + ' 自动封盘');
    else if (['draft','open'].includes(q.status)) parts.push('手动封盘');
    return note(parts.join(' · '));
  }

  function notices(q) {
    const list = box('quiz-notices');
    for (const item of q.notices) {
      const text = (events[item.event] || item.event) + '公告 ' + (delivery[item.status] || item.status);
      list.append(node('span', text, item.status === 'sent' ? 'quiz-win' : 'quiz-warn'));
    }
    return list;
  }

  function distribution(q) {
    const list = box('quiz-distribution');
    let buckets = q.distribution;
    if (q.kind !== 'choice') {
      if (!q.count) return note('还没有人参与。');
      if (!q.entries) return note('独赢可得 ' + number(q.pool) + ' 币（含本金），并列时平分奖池。');
      const answers = new Map();
      for (const item of q.entries) answers.set(item.answer,(answers.get(item.answer) || 0) + 1);
      buckets = [...answers].map(([answer,count]) => ({
        answer:answer + q.unit, count, amount:count*q.fee
      }));
    }
    for (const item of buckets) {
      const bar = node('progress');
      bar.max = q.pool || 1;
      bar.value = item.amount;
      const label = item.answer + (item.label && item.label !== item.answer ? '  ' + item.label : '');
      bar.setAttribute('aria-label', label + ' 投入占比');
      const odds = !q.answer && q.status !== 'cancelled' && item.amount && item.multiplier ? ' · 约 ' + item.multiplier + ' 倍' : '';
      list.append(box('quiz-share', node('strong',label), node('span', item.count + ' 人 · ' + number(item.amount) + ' 币' + odds), bar));
    }
    if (q.pool && q.kind === 'choice' && !q.answer && q.status !== 'cancelled') list.append(note('按当前奖池估算回报，倍数含本金。'));
    return list;
  }

  function entries(list, showResult) {
    const rows = box('quiz-entries');
    if (!list.length) empty(rows, '无人参与。');
    for (const item of list) {
      const distance = item.distance !== '' && item.distance != null && showResult ? ' · 误差 ' + item.distance : '';
      const row = box('quiz-row', box('', node('strong',item.name), note('QQ ' + item.uid)),
        box('', node('span', item.answer + distance), note('投入 ' + number(item.amount))));
      if (showResult) row.append(box('quiz-end',delta(item.net), note('返还 ' + number(item.payout))));
      rows.append(row);
    }
    return rows;
  }

  function modal(title) {
    const d = dialog(title);
    d.element.classList.add('quiz-dialog');
    d.element.setAttribute('aria-label',title);
    d.error.setAttribute('role','alert');
    d.body.className = 'workspace-form';
    d.element.querySelector('header h2').append(node('small',state.group.group.name + ' · 群 ' + state.group.group.id,'quiz-note'));
    return d;
  }

  function submit(d, title, fn, options = {primary:true}) {
    const b = button(title, async () => {
      d.error.textContent = '';
      try {
        const pending = fn();
        if (!pending) return;
        d.element.inert = true;
        d.element.oncancel = e => e.preventDefault();
        await pending;
      } catch (error) {
        d.error.textContent = error.message;
        d.error.scrollIntoView({block:'nearest'});
      } finally {
        d.element.inert = false;
        d.element.oncancel = null;
      }
    }, options);
    d.footer.append(b);
    return b;
  }

  function editor(original, editing, save) {
    const d = modal(editing ? '编辑草稿' : original.id ? '复制为新题' : '快捷出题');
    const form = node('form', undefined, 'workspace-form');
    form.onsubmit = e => e.preventDefault();
    const picker = box('');
    const title = field(form, '题目', 'title', original.title || '');
    title.maxLength = 80;
    title.required = true;
    title.placeholder = '输入问题，最多 80 字';
    const choice = box('workspace-form'), options = box('quiz-options');
    const add = button('＋ 添加选项', () => appendOption('').focus());
    function renumber() {
      const rows = [...options.children];
      rows.forEach((row,i) => {
        const key = option(i);
        row.firstChild.textContent = key;
        row.querySelector('input').setAttribute('aria-label','选项 ' + key);
        const remove = row.querySelector('button');
        remove.setAttribute('aria-label','移除选项 ' + key);
        remove.disabled = rows.length <= 2;
      });
      add.hidden = rows.length >= 8;
    }
    function appendOption(value) {
      const input = node('input',undefined,'workspace-input');
      input.maxLength = 30;
      input.required = true;
      input.value = value;
      input.placeholder = '填写选项';
      const row = box('',node('strong'),input,button('移除', () => { row.remove(); renumber(); }));
      options.append(row);
      renumber();
      return input;
    }
    for (const value of original.options?.length ? original.options : ['', '']) appendOption(value);
    choice.append(note('2–8 个选项，每人选一项，自定投入竞猜币。'), options, add);

    const closest = box('workspace-form',note('与真实结果最接近者赢，并列时平分奖池。'));
    const fee = field(closest, '统一入场（竞猜币）', 'fee', original.fee || 100, 'number');
    fee.min = 1;
    fee.required = true;
    const numeric = box('quiz-fields');
    const unit = field(numeric,'单位（可选）','unit',original.unit || '');
    unit.maxLength = 10;
    const precision = select(numeric,'数字精度','precision', [...Array(5)].map((_,i) => [String(i), i ? '最多 ' + i + ' 位小数' : '整数']), String(original.precision ?? 0));
    const clock = box('workspace-form');
    const date = field(clock, '基准日期（北京时间）', 'date', original.date || local(Date.now()/1000).slice(0,10), 'date');
    date.required = true;
    const hint = note('');
    closest.append(numeric,clock,hint);
    const limits = {};
    for (const key of ['number','time','duration']) {
      const group = box(key === 'time' ? 'workspace-form' : 'quiz-fields');
      const type = key === 'time' ? 'datetime-local' : 'text';
      const inputs = ['minimum','maximum'].map((name,i) => {
        let value = key === original.kind ? original[name] || '' : '';
        if (key === 'time' && value) value = value.includes(' ') ? value.replace(' ','T') : original.date + 'T' + value;
        const input = field(group, (i ? '上限' : '下限') + '（可选）', name, value, type);
        if (key === 'time') input.step = 1;
        else input.placeholder = key === 'duration' ? '时:分:秒' : '不限';
        return input;
      });
      limits[key] = {group, inputs};
      closest.append(group);
    }
    const settings = box('');
    form.append(choice,closest,settings);
    const deadline = field(settings, '自动封盘（北京时间，可选）', 'deadline',
      editing && original.deadline ? local(original.deadline) : '', 'datetime-local');
    deadline.step = 1;
    settings.append(note('留空时保持开盘，直到手动封盘。'));
    let kind;
    function switchKind(key) {
      kind = key;
      picker.replaceChildren(choices('玩法', kinds, kind, switchKind));
      hint.textContent = {
        number:'允许负数，最多保留 4 位小数。',
        time:'仅填写时刻时按基准日期计算。跨日请指定完整日期，精确到秒。',
        duration:'填写时:分:秒或分:秒，例如 1:30:00 表示 90 分钟。'
      }[key] || '';
      choice.hidden = key !== 'choice';
      closest.hidden = key === 'choice';
      numeric.hidden = key !== 'number';
      clock.hidden = key !== 'time';
      for (const [name,{group}] of Object.entries(limits)) group.hidden = name !== key;
      for (const input of form.querySelectorAll('input, select')) input.disabled = !!input.closest('[hidden]');
    }
    switchKind(original.kind);
    d.body.append(picker,form);
    function send(open) {
      if (!form.reportValidity()) return;
      const payload = {title:title.value.trim(), kind, deadline:deadline.value ? Date.parse(deadline.value + '+08:00')/1000 : 0};
      if (editing) Object.assign(payload,ref(original));
      if (kind === 'choice') payload.options = [...options.querySelectorAll('input')].map(el => el.value.trim());
      else {
        payload.fee = Number(fee.value);
        if (kind === 'number') Object.assign(payload,{unit:unit.value.trim(),precision:Number(precision.value)});
        if (kind === 'time') payload.date = date.value;
        for (const input of limits[kind].inputs) payload[input.name] = input.value.trim().replace('T',' ');
      }
      return save(d, payload, open);
    }
    submit(d,'保存草稿', () => send(false), {});
    submit(d,'保存并预览开盘', () => send(true));
    title.focus();
  }

  function result(q, data) {
    const wrap = box('quiz-result');
    wrap.append(node('strong','结果 · ' + answerText(q,data.answer)));
    const nearest = data.nearest ? ' · 最小误差 ' + data.nearest : '';
    if (data.pool && !data.winners) wrap.append(note('无人猜中，全部投入原路退回。'));
    wrap.append(note(data.winners + ' 人猜中' + nearest + ' · 奖池 ' + number(data.pool) + ' 币'));
    return wrap;
  }

  function answerField(d,q) {
    if (q.kind === 'choice') {
      const items = q.options.map((label,i) => [option(i),option(i) + ' · ' + label]);
      return select(d.body,'正确选项','answer',[['','请选择正确选项'], ...items]);
    }
    const label = {time:'真实时刻（北京时间）', duration:'真实时长', number:'真实数值' + (q.unit ? '（' + q.unit + '）' : '')};
    const input = field(d.body,label[q.kind],'answer','',q.kind === 'time' ? 'datetime-local' : 'text');
    if (q.kind === 'time') input.step = 1;
    if (q.kind === 'duration') input.placeholder = '时:分:秒 或 分:秒';
    return input;
  }

  function pager(panel, total, offset, go) {
    if (total <= 20 && !offset) return;
    const bar = box('quiz-pager',note('共 ' + total + ' 条'));
    if (offset > 0) bar.append(button('上一页', () => go(offset-20)));
    if (total > offset+20) bar.append(button('下一页', () => go(offset+20)));
    panel.append(bar);
  }

  let timer;
  function clear() {
    clearTimeout(timer);
  }

  async function render(root,gid,token) {
    const path = 'groups/' + gid + '/quiz';
    const app = box('quiz');
    root.append(app);
    const current = () => live(token) && app.isConnected;
    const get = params => api(path + '?' + new URLSearchParams(params));
    let tab = 'active', board = 'wealth', query = '', offset = 0, membersOffset = 0, revision = 0;

    let snapshot = '';
    function paused() {
      return document.hidden || document.querySelector('dialog[open], button:active') ||
        document.activeElement.matches('input,textarea,select,[contenteditable]');
    }

    // Schedule from completion, so a slow service cannot pile up background reads.
    function schedule() {
      if (!current() || tab !== 'active') return;
      timer = setTimeout(() => {
        if (!current()) return;
        if (paused()) schedule();
        else load('active', true);
      }, 9000);
    }

    // Keep retries idempotent within one dialog, including a lost response to a draft creation.
    async function post(d, action, payload) {
      const key = JSON.stringify([action,payload]);
      if (d.key !== key) {
        d.key = key;
        d.op = crypto.randomUUID();
      }
      return api(path,{action,payload,operation_id:d.op});
    }

    async function finish(d, data, next = tab) {
      d.element.close();
      if (!current()) return;
      notice(data.message);
      await load(next);
    }

    async function preview(d, action, q, payload) {
      const data = await post(d,action,payload);
      if (!current() || !d.element.open) return;
      const p = data.preview;
      d.body.replaceChildren(node('strong','#' + q.id + '  ' + q.title), rules(q));
      if (action === 'open' && q.kind === 'choice') {
        d.body.append(...q.options.map((label,i) => node('div',option(i) + ' · ' + label)));
      }
      if (action === 'settle') d.body.append(result(q,p), entries(p.entries, true));
      if (action === 'cancel') d.body.append(node('strong',q.count + ' 人参与 · 共退还 ' + number(q.pool) + ' 币'));
      d.body.append(node('p',data.message,'quiz-summary'),note('请在 5 分钟内确认。'));
      d.footer.replaceChildren();
      if (action === 'settle') d.footer.append(button('修改结果', () => { d.element.close(); settle(q); }));
      const label = {open:'确认开盘',cancel:'确认取消',settle:'确认结算'}[action];
      submit(d,label,async () => finish(d, await post(d,'confirm',{token:data.token})),
        action === 'cancel' ? {danger:true} : {primary:true});
      d.element.scrollTop = 0;
    }

    function check(q,action) {
      const d = modal(action === 'open' ? '开盘预览' : '取消预览');
      d.body.append(note('正在读取预览…'));
      return preview(d, action, q, ref(q)).catch(e => {
        d.body.replaceChildren();
        d.error.textContent = e.message;
      });
    }

    function edit(q,editing = false) {
      editor(q,editing,async (d,payload,open) => {
        const data = await post(d,'save',payload);
        if (!current()) return;
        d.element.close();
        const loading = load('active');
        if (open) await check(data.round,'open');
        else notice(data.message);
        await loading;
      });
    }

    function close(q) {
      const d = modal('提前封盘');
      d.body.append(node('strong','#' + q.id + '  ' + q.title),note('封盘后停止接受竞猜，待真实结果公布后再结算。'));
      submit(d,'确认封盘',async () => finish(d,await post(d,'close',ref(q))));
    }

    function settle(q) {
      const d = modal('结算预览');
      d.body.append(node('strong','#' + q.id + '  ' + q.title),rules(q));
      const input = answerField(d,q);
      input.required = true;
      submit(d,'预览结算',() => {
        if (input.reportValidity()) return preview(d,'settle',q,{...ref(q),answer:input.value.trim().replace('T',' ')});
      });
    }

    async function detail(q) {
      const d = modal('参与明细');
      const data = await readDialog(d,{qid:q.id});
      if (!data) return;
      const item = data.detail;
      d.body.append(node('strong','#' + item.id + '  ' + item.title), rules(item), notices(item));
      if (item.answer) d.body.append(result(item,item));
      if (item.kind === 'choice' || item.count) d.body.append(distribution(item));
      d.body.append(entries(item.entries,['settled','cancelled'].includes(item.status)));
    }

    function round(q) {
      const panel = card('');
      panel.classList.add('quiz-round');
      panel.dataset.round = q.id;
      const draft = q.status === 'draft', open = q.status === 'open', closed = q.status === 'closed';
      const tag = badge(states[q.status],open,closed);
      const header = box('quiz-head',tag, note('#' + q.id + ' · ' + kinds[q.kind]));
      if (!draft) header.append(node('strong',q.count + ' 人 · ' + number(q.pool) + ' 币'));
      panel.append(header,node('h3',q.title),rules(q));
      if (draft && q.options.length) panel.append(note(q.options.map((s,i) => option(i) + ' ' + s).join(' · ')));
      if (q.answer) {
        panel.append(result(q,q));
        if (q.top.length) panel.append(note('获胜成员 · ' + q.top.map(w => w.name + ' ' + signed(w.net)).join('，')));
      }
      if (open || closed) panel.append(distribution(q));
      if (q.notices.length) panel.append(notices(q));
      const actions = box('quiz-actions');
      if (open) actions.append(button('提前封盘',() => close(q),{primary:true}));
      if (closed) actions.append(button('录入结果',() => settle(q),{primary:true}));
      if (draft) actions.append(button('开盘',() => check(q,'open'),{primary:true}),button('编辑',() => edit(q,true)));
      else actions.append(button('参与明细',() => detail(q)));
      actions.append(button('复制出题',() => edit(q)));
      if (open || closed) actions.append(button('取消退款',() => check(q,'cancel'),{danger:true}));
      if (draft) actions.append(button('取消草稿',() => check(q,'cancel'),{danger:true}));
      panel.append(actions);
      return panel;
    }

    function active(data) {
      const liveRounds = data.rounds.filter(q => ['open','closed'].includes(q.status));
      const drafts = data.rounds.filter(q => q.status === 'draft');
      const stats = data.stats;
      const main = box('quiz-main');
      main.append(metrics([['进行中',stats.open],['待结算',stats.closed],['总奖池',number(stats.pool)],['群账户',number(stats.members)]]));
      for (const q of liveRounds) main.append(round(q));
      const quick = card('快捷出题');
      const launchers = box('quiz-launch');
      for (const [kind,name] of Object.entries(kinds)) {
        const b = button(name,() => edit({kind}));
        b.dataset.kind = kind;
        b.setAttribute('aria-label',name);
        launchers.append(b);
      }
      quick.append(launchers);
      const side = box('quiz-side',quick,node('h3','草稿 · ' + drafts.length));
      for (const q of drafts) side.append(round(q));
      if (!drafts.length) side.append(note('保存的草稿会出现在这里。'));
      if (!liveRounds.length) empty(main, '当前没有进行中的竞猜。选择玩法出题，或打开一份草稿。');
      app.append(box('quiz-columns',main,side));
    }

    async function readDialog(d,params) {
      d.body.append(note('正在读取…'));
      try {
        const data = await get(params);
        if (current() && d.element.open) return data;
      } catch (error) {
        d.error.textContent = error.message;
      } finally {
        d.body.replaceChildren();
      }
    }

    async function account(uid) {
      const d = modal('账户明细');
      const data = await readDialog(d,{uid,board});
      if (!data) return;
      const {account:u,ledger,history} = data;
      if (!u) return empty(d.body,'该成员还没有竞猜账户。');
      d.body.append(node('strong',u.name + ' · QQ ' + u.uid),
        metrics([['总财富',number(u.wealth)],['可用',number(u.balance)],['锁定',number(u.locked)],['净盈利',signed(u.profit)]]),
        note('参与 ' + u.plays + ' 次 · 猜中 ' + u.wins + ' 次 · 胜率 ' + u.rate + '% · 单次最高盈利 ' + number(u.best)));
      const toggle = box(''), rows = box('');
      function show(view) {
        toggle.replaceChildren(choices('账户记录',{ledger:'竞猜币流水',history:'参与记录'},view,show));
        rows.replaceChildren();
        if (view === 'ledger') {
          for (const item of ledger) {
            const title = (item.qid ? '#' + item.qid + ' · ' : '') + item.reason;
            rows.append(box('quiz-row',box('',node('strong',title),note(stamp(item.at))),box('quiz-end',delta(item.delta),note('余额 ' + number(item.balance)))));
          }
        } else {
          for (const item of history) {
            const title = '#' + item.qid + ' · ' + item.title;
            const details = item.answer + ' · 投入 ' + number(item.amount) + ' · ' + states[item.status];
            rows.append(box('quiz-row',box('',node('strong',title),note(details)),box('quiz-end',delta(item.net),note('返还 ' + number(item.payout)))));
          }
        }
        if (!rows.children.length) empty(rows,'暂无记录。');
      }
      show('ledger');
      d.body.append(toggle,note('最近 30 条 · 北京时间'),rows);
    }

    function people(data,ranking) {
      const panel = card('');
      if (ranking) {
        panel.append(choices('群排行榜',boards,board,key => { board = key; return load(tab); }),
          note({wealth:'总财富包含可用余额和已锁定的投入。',profit:'按累计净盈利排名。',rate:'参与至少 10 次后进入胜率榜。',plays:'按累计参与次数排名。'}[board]));
      } else {
        const search = node('input',undefined,'workspace-input');
        search.type = 'search';
        search.value = query;
        search.placeholder = '搜索昵称或 QQ 号';
        search.setAttribute('aria-label',search.placeholder);
        const find = () => { query = search.value.trim(); membersOffset = 0; return load(tab); };
        const go = button('搜索',find);
        search.onkeydown = e => { if (e.key === 'Enter' && !e.isComposing) go.click(); };
        panel.append(box('quiz-search',search,go),note('本群 ' + data.stats.members + ' 个账户 · 流通 ' + number(data.stats.circulation) + ' 竞猜币'));
      }
      const list = ranking ? data.board : data.members;
      if (!list.length) empty(panel,ranking ? '暂时没有人上榜。' : '没有匹配的群账户。');
      for (const u of list) {
        const row = box('quiz-row');
        if (ranking) row.append(node('strong',u.rank,'quiz-rank'));
        const title = box('quiz-user',node('strong',u.name),note('QQ ' + u.uid));
        const value = ranking ? {wealth:number(u.wealth) + ' 币',profit:signed(u.profit) + ' 币',rate:u.rate + '%',plays:u.plays + ' 次'}[board] : '可用 ' + number(u.balance);
        const sub = ranking ? u.wins + ' 胜 / ' + u.plays + ' 次' : '锁定 ' + number(u.locked);
        row.append(title,box('quiz-end',node('strong',value),note(sub)),button('查看流水',() => account(u.uid)));
        panel.append(row);
      }
      if (!ranking) pager(panel,data.members_total,membersOffset,n => { membersOffset = n; return load(tab); });
      app.append(panel);
    }

    async function load(next,quiet = false) {
      clear();
      const request = ++revision;
      let data;
      try {
        data = await get({board,query,offset,members_offset:membersOffset});
      } catch (error) {
        if (current() && request === revision) {
          if (quiet) return schedule();
          notice(error.message,true);
          app.replaceChildren(button('重新读取',() => load(next)));
        }
        return;
      }
      if (!current() || request !== revision) return;
      tab = next;
      schedule();
      const signature = tab === 'active' ? JSON.stringify([data.enabled,data.stats,
        data.rounds.filter(q => ['draft','open','closed'].includes(q.status))]) : '';
      if (quiet && (signature === snapshot || paused())) return;
      snapshot = signature;
      const focus = document.activeElement;
      const focusedRound = focus.closest('.quiz-round')?.dataset.round;
      const anchor = quiet && [...app.querySelectorAll('.quiz-round')].find(el => el.getBoundingClientRect().bottom > 100);
      const top = anchor && anchor.getBoundingClientRect().top;
      if (!quiet) showMessage('workspace-error','');
      app.replaceChildren(box('quiz-head',node('h2','竞猜中心'),note('北京时间'),button('＋ 出题',() => edit({kind:'choice'}),{primary:true})),
        choices('竞猜中心',{active:'题目',history:'历史',members:'群账户',ranking:'排行榜'},tab,load));
      if (!data.enabled) {
        const warning = note('竞猜功能已关闭。');
        warning.append(window.KurisuUI.link('前往全局功能','#global/settings','control-link'));
        app.append(warning);
      }
      if (tab === 'active') active(data);
      else if (tab === 'history') {
        for (const q of data.rounds) if (['settled','cancelled'].includes(q.status)) app.append(round(q));
        if (!data.total) empty(app,'还没有已结束的竞猜。');
        pager(app,data.total,offset,n => { offset = n; return load(tab); });
      } else people(data,tab === 'ranking');
      if (!data.enabled) {
        for (const b of app.querySelectorAll('.quiz-head button,.quiz-launch button,.quiz-actions button')) {
          if (b.textContent !== '参与明细') b.disabled = true;
        }
      }
      if (quiet) {
        if (focus.matches('button') && !focus.isConnected) {
          const replacement = [...app.querySelectorAll('button')].find(b =>
            b.textContent === focus.textContent && b.closest('.quiz-round')?.dataset.round === focusedRound);
          replacement?.focus({preventScroll:true});
        }
        const same = anchor && app.querySelector('[data-round="' + anchor.dataset.round + '"]');
        if (same) window.scrollBy(0,same.getBoundingClientRect().top-top);
      }
    }
    await load(tab);
  }
  return {render,clear};
})();
