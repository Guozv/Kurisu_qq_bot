"use strict";
window.KurisuRelay = (() => {
  const U = window.KurisuUI;
  const {node, link, button, card, field, select, badge, empty, stamp, api, live} = U;
  const pages = [
    ['', '概览'], ['sources', '来源群'], ['library', '素材库'], ['rules', '转发规则'],
    ['picks', 'AI 精选'], ['blind', '模型盲测'], ['deliveries', '投递记录']
  ];
  const href = key => '#groups/relay' + (key ? '/' + key : '');
  const kinds = {forward:'合并转发', image:'图片'};
  const supported = item => Object.hasOwn(kinds,item.kind);
  const scope = '仅采集现成的合并转发聊天记录和纯图片消息（单图、多图、梗图、GIF）。跳过普通对话、QQ 商城表情和纯表情刷屏。';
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
  const more = (key, label) => link(label, href(key), 'control-link');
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

  function photo(gid, id) {
    const img = node('img');
    img.alt = '素材图片';
    img.loading = 'lazy';
    img.src = '/api/workspace/relay/image/' + encodeURIComponent(gid) + '/' + encodeURIComponent(id);
    img.onerror = () => img.replaceWith(note('图片已失效'));
    const open = node('button', undefined, 'relay-photo');
    open.type = 'button';
    open.setAttribute('aria-label','放大图片');
    open.append(img);
    open.onclick = () => {
      const d = modal('查看图片');
      d.body.append(img.cloneNode());
    };
    return open;
  }
  function content(item,anonymous=false) {
    const body = box('relay-content');
    const speakers = new Map();
    for (const part of item.nodes) {
      const row = box('relay-part');
      if (anonymous) row.append(note(part.speaker));
      else if (item.kind === 'forward') {
        if (!speakers.has(part.speaker)) speakers.set(part.speaker,speakers.size+1);
        row.append(note('成员 ' + speakers.get(part.speaker)));
      }
      if (part.text) row.append(node('p',part.text));
      if (part.images.length) row.append(actions(...part.images.map(id => photo(item.gid,id))));
      body.append(row);
    }
    return body;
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
      note('已生成 ' + blind.ready + ' 组')), bar);
  };
  function deliveries(data, limit) {
    const list = card('');
    list.append(head(limit?'最近投递':'投递记录', limit ? more('deliveries','全部记录') : note('按目标群显示实际回执')));
    for (const item of data.deliveries.slice(0,limit)) {
      const row = box('relay-stack',node('strong',groupName(data,item.gid) + ' → ' + groupName(data,item.target)),
        note(stamp(item.at) + ' · ' + item.count + ' 条'));
      if (item.error) row.append(node('p',item.error,'relay-warning'));
      list.append(box('relay-row',row,status(item.status)));
    }
    if (!data.deliveries.length) list.append(note('暂无投递。发送后可在这里核对每个目标群的回执。'));
    return list;
  }
  function jobs(data) {
    const list = card('后台任务');
    const labels = {backfill:'历史补拉', probe:'模型探测', blind_start:'盲测', trial:'规则试运行', send:'手动发送'};
    for (const job of data.jobs) {
      list.append(box('relay-row',box('',node('strong',labels[job.action] || job.action),
        note(stamp(job.at) + ' · ' + job.message)),status(job.status)));
    }
    if (!data.jobs.length) list.append(note('暂无后台任务'));
    return list;
  }
  function overview(data) {
    const stats = data.stats, blind = data.blind;
    const metrics = box('relay-metrics');
    for (const [label,value,key] of [
      ['今日采集',stats.today_collected,'library'], ['今日评分',stats.today_scored,'picks'],
      ['今日发送',stats.today_sent,'deliveries'], ['今日跳过',stats.today_skipped,'picks']
    ]) {
      const a = link('',href(key),'');
      a.append(note(label),node('strong',Number(value).toLocaleString('zh-CN')));
      metrics.append(a);
    }
    metrics.append(note('本地预筛跳过 '+Number(stats.prefiltered ?? 0).toLocaleString('zh-CN')+' 条候选'));
    const sources = data.sources.filter(s => s.enabled).length;
    const rules = data.rules.filter(r => r.enabled).length;
    const setup = card('');
    setup.append(head('跨群转发',badge(!available(data)?'禁止发送':rules?'自动转发已开启':'自动转发已关闭',!!rules && available(data))),note(scope));
    const storage = stats.bytes<1048576 ? Math.ceil(stats.bytes/1024)+' KB' : (stats.bytes/1048576).toFixed(1)+' MB';
    const steps = [
      ['sources','来源群',sources ? sources+' 个群已开启采集' : '确认群成员知情并授权后开启采集'],
      ['library','素材库',stats.count + ' 条素材 · ' + storage],
      ['blind','模型盲测',available(data)?'已选择 '+models[blind.model]:'盲选 Qwen 与 GPT 的精选结果后再选模型'],
      ['rules','转发规则',rules?rules+' 条规则已启用':'保存规则并试运行，确认效果后手动启用']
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
    return box('relay-stack',metrics,box('relay-columns',setup,box('relay-stack',test,deliveries(data,3))),jobs(data));
  }

  function sourceEditor(data,gid,s) {
    const d = modal('采集授权');
    d.body.append(node('strong',groupLabel(data,gid)),
      note(scope),note('持续收集新素材，历史需手动补拉。最多暂存 72 小时。采集不改变群聊授权，也不会自动启用转发。'));
    const consent = check(d.body,'我已告知群成员采集及跨群使用范围，并取得授权');
    d.body.append(node('strong','模型授权（可选）'),note('不勾选时仅在本地采集。文字筛选只用已打包的聊天记录。变更授权或暂停会停用相关规则。'));
    const text = check(d.body,'允许向 Qwen 与 GPT 发送脱敏文字进行筛选',s?.models);
    const images = check(d.body,'允许向 Qwen 与 GPT 发送图片进行筛选',s?.images);
    text.onchange = () => {
      images.disabled = !text.checked;
      if (!text.checked) images.checked = false;
    };
    text.onchange();
    d.body.append(note('图片可能包含可识别的昵称、头像和水印，无法保证自动去除。'));
    const save = d.action(s?.enabled?'保存授权':'确认开启', () => data.act('source',{
      gid,rev:s?.rev || 0,enabled:true,models:text.checked,images:images.checked,confirmed:consent.checked
    },d),primary);
    save.disabled = true;
    consent.onchange = () => { save.disabled = !consent.checked; };
  }
  function backfill(data,gid) {
    const d = modal('补拉历史消息');
    d.body.append(node('strong',groupLabel(data,gid)),note(scope),note('补拉只入库，不触发自动转发。'));
    const count = select(d.body,'消息数量','count',[50,100,200,500].map(n => [String(n),'最近 '+n+' 条']));
    d.action('开始补拉',() => data.act('backfill',{gid,count:Number(count.value)},d),primary);
  }
  function sources(data) {
    const panel = card('');
    const refresh = button('刷新群目录',() => U.job('ui.refresh',{kind:'groups',force:true}));
    panel.append(head('来源群',refresh),note(scope),note('仅限已加入的群。开启或变更授权请先刷新群目录，并在 5 分钟内确认。仅采集模式不会授权机器人在群里聊天。'));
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
        src.append(note(extra.join('　')));
        if (s?.report) src.append(note(s.report));
        const buttons = actions();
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

  function canSend(data,items) {
    return available(data) && items.length===1 && supported(items[0]) && !items[0].excluded && !items[0].incomplete &&
      data.sources.some(s => s.enabled && s.gid===items[0].gid);
  }
  function preview(data,item) {
    const d = modal('选择目标群');
    const dest = multi(d.body,'已加入且已授权的目标群（最多 10 个）',targets(data).filter(([id]) => id!==item.gid));
    d.body.append(note(item.kind==='forward'?'仅发送这份打包好的聊天记录。':'仅发送本条消息中的图片。请检查图内昵称和水印。'));
    d.action('生成预览',async () => {
      const groups = dest();
      if (!groups.length || groups.length>10) throw new Error('请选择 1 至 10 个目标群。');
      const result = await data.post('preview',{ids:[item.id],targets:groups});
      if (!d.element.open) return;
      if (result.items.length!==1) throw new Error('一次只能发送一件素材，请重新选择。');
      d.element.querySelector('h2').textContent = '核对匿名内容';
      d.body.replaceChildren(node('strong','发送至 '+result.targets.map(id => groupLabel(data,id)).join('、')),
        note(result.message),content(result.items[0],true));
      d.footer.replaceChildren();
      d.action('确认发送',() => data.act('send',{token:result.token,confirmed:true},d),primary);
    },primary);
  }
  async function library(data) {
    const filters = card('');
    filters.classList.add('relay-stack');
    const controls = box('relay-filters');
    const gid = select(controls,'来源群','gid',[['','全部来源'],...data.sources.map(s => [s.gid,groupLabel(data,s.gid)])]);
    const kind = select(controls,'消息类型','kind',[['','全部类型'],...Object.entries(kinds)]);
    const query = field(controls,'关键词','query','','search');
    query.maxLength = 80;
    query.placeholder = '内容、昵称或 QQ 号';
    const panel = box('relay-list');
    const tools = box('relay-tools');
    const nav = box('relay-head');
    let seq = 0;
    async function load(offset) {
      const request = ++seq;
      const params = new URLSearchParams({gid:gid.value,kind:kind.value,query:query.value.trim(),offset,limit:40});
      const {items:rows,total} = await api('relay/items?'+params);
      const items = rows.filter(supported);
      if (!live(data.token) || request!==seq) return;
      if (offset && !items.length) return load(0);
      panel.replaceChildren();
      let anchor = -1;
      const boxes = items.map((item,index) => {
        const row = node('article',undefined,'relay-item');
        const meta = actions();
        const input = check(meta,'第 '+(index+1)+' 条');
        meta.append(badge(kinds[item.kind]),node('strong',groupName(data,item.gid)),
          note([item.name,stamp(item.at)].filter(Boolean).join(' · ')));
        if (item.historical) meta.append(badge('历史'));
        if (item.excluded) meta.append(badge('已排除',false,true));
        if (item.incomplete) meta.append(badge('内容不全，仅预览',false,true));
        input.onclick = e => {
          if (e.shiftKey && anchor>=0) range(anchor,index);
          anchor = index;
          update();
        };
        row.append(meta,content(item));
        panel.append(row);
        return input;
      });
      function range(start,end) {
        const section = boxes.slice(Math.min(start,end),Math.max(start,end)+1);
        section.forEach(input => { input.checked = true; });
      }
      function update() {
        const picked = items.filter((item,i) => boxes[i].checked);
        const ids = picked.map(i => i.id);
        const disabled = !picked.length;
        const restore = !disabled && picked.every(i => i.excluded);
        tools.replaceChildren(node('strong','已选 '+ids.length+' / '+total+' 条'),
          button('连续选择',() => {
            range(boxes.findIndex(i => i.checked),boxes.findLastIndex(i => i.checked));
            update();
          },{disabled:ids.length<2}),
          button('取消选择',() => { boxes.forEach(input => { input.checked = false; }); anchor = -1; update(); },{disabled}),
          button(restore?'恢复':'排除',() => data.act('exclude',{ids,excluded:!restore}),{disabled}),
          button('删除',() => confirmAction('删除素材','永久删除所选 '+ids.length+' 条素材？','确认删除',
            d => data.act('delete',{ids,confirmed:true},d),dangerous),{danger:true,disabled}),
          button('预览发送',() => preview(data,picked[0]),{primary:true,disabled:!canSend(data,picked)}));
      }
      update();
      if (!items.length) empty(panel,'没有匹配的素材。可以更改筛选条件，或到来源群补拉历史。');
      nav.replaceChildren(button('上一页',() => load(offset-40),{disabled:!offset}),
        note('第 '+(offset/40+1)+' 页 · 共 '+total+' 条'),button('下一页',() => load(offset+40),{disabled:offset+40>=total}));
      data.reload = () => load(offset);
    }
    const search = button('筛选',() => load(0),primary);
    controls.append(search);
    query.onkeydown = e => { if (e.key==='Enter' && !e.isComposing) search.click(); };
    filters.append(head('素材库',more('sources','管理来源群')),controls,
      note(scope),note('一次只能预览发送一件素材。勾选首尾后点「连续选择」可批量排除、恢复或删除。'));
    if (!available(data)) filters.append(more('blind','完成盲测并选定模型后可发送'));
    await load(0);
    return box('relay-stack',filters,tools,panel,nav);
  }

  function ruleEditor(data,r={}) {
    const d = modal(r.id?'编辑规则':'新建规则');
    const form = node('form',undefined,'relay-stack');
    form.onsubmit = e => e.preventDefault();
    d.body.append(form);
    Object.assign(field(form,'规则名称','name',r.name),{required:true,maxLength:48});
    const src = data.sources.map(s => [s.gid,groupLabel(data,s.gid)+(s.enabled?'':'（暂停）')]);
    const from = multi(form,'来源群',src,r.sources);
    const to = multi(form,'目标群',targets(data),r.targets);
    const pair = () => { const row = box('relay-fields'); form.append(row); return row; };
    function number(parent,label,key,value,min,max) {
      const input = field(parent,label,key,r[key] ?? value,'number');
      input.min = min;
      if (max!=null) input.max = max;
      input.required = true;
    }
    const scoring = pair();
    const model = select(scoring,'筛选模型','model',Object.entries(models),r.model || data.blind.model);
    number(scoring,'最低评分','threshold',75,1,100);
    const fallback = check(form,'Qwen 仅支持文字时，允许将纯图发给 GPT',r.gpt_images);
    model.onchange = () => { fallback.parentElement.hidden = model.value!=='qwen'; };
    model.onchange();
    const text = field(form,'自然语言筛选标准','standard',r.standard ?? '有意思的现成聊天记录、抽象梗图、反转','textarea');
    text.maxLength = 600;
    text.placeholder = '例如，保留有反转的聊天记录和有意思的梗图。';
    const types = multi(form,'素材类型（不选则两类都收）',Object.entries(kinds),r.kinds);
    form.append(note(modelScope));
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
    number(limits,'每个目标群每小时最多批次','hourly',6,1,6);
    const enabled = check(form,'保存后启用自动转发',r.enabled);
    const gate = () => {
      enabled.disabled = !available(data) || model.value!==data.blind.model;
      if (enabled.disabled) enabled.checked = false;
    };
    model.addEventListener('change',gate);
    gate();
    form.append(note('只有完成 20 组盲测且使用选定模型的规则，才能启用自动转发。'));
    d.action('保存规则',() => {
      if (!form.reportValidity()) return;
      const rule = {...Object.fromEntries(new FormData(form)),id:r.id || '',rev:r.rev || 0,
        enabled:enabled.checked,gpt_images:model.value==='qwen' && fallback.checked,sources:from(),targets:to(),kinds:types()};
      if (!rule.sources.length || !rule.targets.length) throw new Error('请勾选来源群和目标群。');
      if (rule.sources.some(id => rule.targets.includes(id))) throw new Error('来源群和目标群不能重叠。');
      for (const [,,key] of lists) rule[key] = rule[key].split(/[,，\n]/).map(v => v.trim()).filter(Boolean);
      for (const key of ['threshold','repeats','delay','hourly']) rule[key] = Number(rule[key]);
      return data.act('rule',{rule,confirmed:true},d);
    },primary);
  }
  function rules(data) {
    const panel = card('');
    panel.append(head('转发规则',button('新建规则',() => ruleEditor(data),primary)),
      note(available(data)?'试运行将调用选定模型，结果进入 AI 精选，不会投递。':'尚未选定模型。试运行只做本地筛选，不评分、不投递。'));
    const names = ids => ids.map(id => groupName(data,id)).join('、');
    for (const r of data.rules) {
      const ref = {id:r.id,rev:r.rev};
      const desc = box('',actions(node('h3',r.name),badge(r.enabled?'已开启':'已关闭',r.enabled)),
        note(names(r.sources)+' → '+names(r.targets)),
        note(models[r.model]+' · '+r.threshold+' 分起 · 延迟 '+r.delay+' 秒 · 每小时最多 '+r.hourly+' 批'));
      const run = button('试运行',() => data.act('trial',ref));
      const toggle = button(r.enabled?'停用':'启用',() => confirmAction(r.enabled?'停用规则':'启用自动转发',
        r.name+' · '+names(r.sources)+' → '+names(r.targets),r.enabled?'确认停用':'确认启用',
        d => data.act('rule',{rule:{...r,enabled:!r.enabled},confirmed:true},d)),{
          disabled:!r.enabled && (!available(data) || r.model!==data.blind.model)
        });
      panel.append(box('relay-row',desc,actions(run,button('编辑',() => ruleEditor(data,r)),toggle,
        button('删除',() => confirmAction('删除规则','删除「'+r.name+'」？','确认删除',
          d => data.act('remove',{...ref,confirmed:true},d),dangerous),dangerous))));
    }
    if (!data.rules.length) empty(panel,'还没有规则。可先保存一条关闭的规则，再试运行检查效果。');
    return panel;
  }

  function picks(data) {
    const list = box('relay-stack');
    for (const pick of data.picks) {
      if (pick.items.length!==1 || !supported(pick.items[0])) continue;
      const item = card('');
      item.classList.add('relay-stack');
      const rule = data.rules.find(r => r.id===pick.rule);
      item.append(head(rule?.name || pick.rule || 'AI 精选',status(pick.status)),
        note(stamp(pick.at)+' · '+(pick.score==null?'未评分':pick.score+' 分')),node('p',pick.reason));
      for (const selected of pick.items) item.append(content(selected));
      item.append(actions(button('预览发送',() => preview(data,pick.items[0]),{disabled:!canSend(data,pick.items)}),
        button('排除素材',() => data.act('exclude',{ids:pick.ids,excluded:true}))));
      list.append(item);
    }
    if (!list.childElementCount) empty(list,'暂无精选结果。可以在转发规则中发起试运行。');
    return box('relay-stack',head('AI 精选',more('rules','管理规则')),list,jobs(data));
  }
  function compare(data,round) {
    const panel = card('');
    panel.classList.add('relay-stack');
    const columns = box('relay-columns');
    for (const key of ['a','b']) {
      const panel = box('relay-option',node('h3','方案 '+key.toUpperCase()));
      for (const item of round[key].items) panel.append(content(item));
      if (!round[key].items.length) panel.append(note('未选中素材'));
      columns.append(panel);
    }
    const all = node('details');
    all.append(node('summary','本轮全部候选 · '+round.items.length+' 条'),...round.items.map(item => content(item)));
    const votes = actions();
    for (const [vote,text] of [['a','选 A'],['b','选 B'],['both','都好'],['neither','都不好']]) {
      votes.append(button(text,async () => {
        votes.inert = true;
        try { await data.act('vote',{id:round.id,vote}); }
        finally { votes.inert = false; }
      }));
    }
    panel.append(node('h2','第 '+(data.blind.voted+1)+' 组'),columns,all,votes);
    return panel;
  }
  function results(data) {
    const report = data.blind.results;
    const panel = card('盲测结果');
    panel.append(note('都好 '+report.both+' 组 · 都不好 '+report.neither+' 组 · 两者选择一致 '+report.same+' 组'));
    const columns = box('relay-columns');
    for (const [model,title] of Object.entries(models)) {
      const m = report[model];
      const option = box('relay-option',head(title,badge('胜出 '+m.wins+' 组',true)),
        note('平均耗时 '+m.ms+' ms · P95 '+m.p95+' ms'),
        note('调用 '+m.calls+' 次 · 错误 '+m.errors+' 次 · '+(m.tokens==null?'Token 用量未返回':m.tokens+' tokens')),
        note('预计每天请求 '+m.daily+' 次'));
      const chosen = model===data.blind.model;
      option.append(button(chosen?'已选 '+title:'选择 '+title,() => confirmAction('选择正式模型',
        '将 '+title+' 用于素材筛选。自动发送仍需单独启用规则。','确认选择',
        d => data.act('select_model',{model,confirmed:true},d)),{disabled:chosen,primary:!chosen}));
      columns.append(option);
    }
    panel.append(columns);
    if (report.examples?.length) {
      const details = node('details');
      details.append(node('summary','复盘分歧与双差样本 · '+report.examples.length+' 组'));
      for (const example of report.examples) {
        const verdict = {qwen:'选择 Qwen',gpt:'选择 GPT',neither:'都不好',both:'都好'};
        const pair = box('relay-columns');
        for (const [key,title] of Object.entries(models)) {
          const pick = example[key];
          const option = box('relay-option',node('h3',title));
          if (pick.reason) option.append(note(pick.reason));
          if (!pick.items.length) option.append(note('暂无可展示的素材'));
          for (const item of pick.items) option.append(content(item));
          pair.append(option);
        }
        details.append(note('当时投票 · '+verdict[example.vote]),pair);
      }
      panel.append(details);
    }
    return panel;
  }
  function blind(data) {
    const {blind,probe} = data;
    const panel = card('');
    panel.classList.add('relay-stack');
    panel.append(head('Qwen 与 GPT',badge(available(data)?'已选 '+models[blind.model]:blind.running?'盲测中':'未选择模型',available(data))),
      progress(blind),note(blind.report || (blind.results?'盲测已完成。':'比较同一组素材的两份匿名精选结果。完成 20 组投票后可选择正式模型。')),
      note(blind.results?'选择或更换模型会停用自动规则并取消待发消息。':
        '盲测会先探测 Qwen 能力，期间禁止所有投递。只有授权模型处理的来源群才会参与。'));
    panel.append(note(modelScope));
    const tools = actions(button('重新探测',() => data.act('probe',{})));
    if (!blind.results && !blind.current) tools.append(button(blind.ready || blind.running?'恢复对比':'开始对比',
      () => confirmAction('启动盲测','将授权素材提交给 Qwen 和 GPT 进行比较，期间不投递消息。',
        '确认开始',d => data.act('blind_start',{},d)),primary));
    const historySources = data.sources.filter(s => s.enabled && s.models);
    if (!blind.results && !blind.current && historySources.length) {
      tools.append(button('从暂存库取样',() => {
        const d = modal('使用已有素材盲测');
        const group = select(d.body,'选一个来源群','source',historySources.map(s => [s.gid,groupLabel(data,s.gid)]));
        d.body.append(note('仅比较选定群的暂存和新增素材，包含手动补拉的内容。历史素材仍不会自动投递。'));
        d.body.append(note(modelScope));
        d.action('确认取样',() => data.act('blind_start',{history_source:group.value,confirmed:true},d),primary);
      }));
    }
    if (blind.history_source && !blind.results) panel.append(note('当前仅比较 '+groupName(data,blind.history_source)+' 的新增和已补拉素材。'));
    panel.append(box('relay-head',note(probe.detail || '尚未探测模型能力'),tools));
    if (blind.running) panel.append(note('每 5 秒自动更新进度'));
    if (probe.available) panel.append(note(probe.vision?'Qwen 支持图片':'Qwen 仅支持文字'));
    const sections = box('relay-stack',panel);
    if (blind.current) sections.append(compare(data,blind.current));
    if (blind.results) sections.append(results(data));
    sections.append(jobs(data));
    return sections;
  }

  async function render(target,page,token) {
    const label = pages.find(([key]) => key===page)[1];
    U.heading('搬屎中心','跨群转发 · '+label,button('刷新状态',U.render));
    const data = await api('relay');
    if (!live(token)) return;
    data.token = token;
    data.post = (action,params) => api('relay/'+action,{...params,operation_id:crypto.randomUUID()});
    data.act = async (action,params,d) => {
      data.pending = true;
      let result;
      try { result = await data.post(action,params); }
      finally { data.pending = false; }
      if (!live(token)) return;
      if (d) d.element.close();
      showMessage('workspace-error','');
      U.notice(result.message);
      await (data.reload || U.render)();
    };
    const renderPage = new Map([['',overview],['sources',sources],['library',library],['rules',rules],
      ['picks',picks],['blind',blind],['deliveries',deliveries]]);
    const content = await renderPage.get(page)(data);
    if (!live(token)) return;
    const root = box('relay',content);
    target.replaceChildren(root);
    if (page==='blind' || page==='deliveries') watch(data,page,root);
  }
  function watch(data,page,root) {
    const canPoll = () => live(data.token) && !data.pending && !document.hidden && !document.querySelector('dialog[open]');
    function schedule() {
      const needed = page==='blind'
        ? data.blind.running || data.jobs.some(j => ['queued','running'].includes(j.status))
        : data.deliveries.some(d => ['pending','sending'].includes(d.status));
      if (!live(data.token) || !needed) return;
      const timer = setTimeout(async () => {
        U.state.timers.delete(timer);
        if (!canPoll()) return schedule();
        try {
          const next = await api('relay');
          if (!canPoll()) return schedule();
          if (page==='blind' && data.blind.current && data.blind.current.id===next.blind.current?.id) {
            Object.assign(data,next);
            root.querySelector('.relay-progress').replaceWith(progress(data.blind));
            root.firstElementChild.lastElementChild.replaceWith(jobs(data));
          } else {
            Object.assign(data,next);
            root.replaceChildren(page==='blind'?blind(data):deliveries(data));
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
