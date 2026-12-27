"use strict";
window.KurisuMemories = (() => {
  const U = window.KurisuUI;
  const source = {owner:'主人更正', self:'本人更正', auto:'自动学习'};
  const statuses = {active:'生效中', pending:'待核对', invalid:'已失效', expired:'已过期', scheduled:'未生效'};
  const categories = {event:'事件', fact:'事实', decision:'约定决定', meme:'群内老梗', discussion:'专题讨论', knowledge:'群内共识'};

  function searchBox(label, limit) {
    const input = U.node('input', undefined, 'workspace-input');
    input.type = 'search';
    input.placeholder = label;
    input.maxLength = limit;
    input.setAttribute('aria-label', label);
    return input;
  }

  function pages(target, offset, total, size, go) {
    target.replaceChildren();
    if (total <= size && !offset) return;
    target.append(U.button('上一页', () => go(Math.max(0, offset-size)), {disabled: !offset}),
      U.node('span', '第 '+(offset/size+1)+' 页，共 '+Math.ceil(total/size)+' 页', 'muted'),
      U.button('下一页', () => go(offset+size), {disabled:offset+size>=total}));
  }

  function profileUsage(profile) {
    const ratio = profile.facts ? Math.round(100*profile.short_lived/profile.facts) : 0;
    return '近期和临时状态 '+profile.short_lived+' 条，占生效画像 '+ratio+'% · 24 小时内到期 '+profile.expiring+' 条';
  }

  function factList(items) {
    const list = U.node('ul', undefined, 'memory-facts');
    for (const item of items) {
      const entry = U.node('li');
      entry.append(U.node('small', [item.kind, source[item.source] || '记录', item.pinned?'置顶':'',
        item.at ? U.stamp(item.at) : '', item.expires_at?'到期 '+U.stamp(item.expires_at):''].filter(Boolean).join(' · '), 'muted'), U.node('p', item.text));
      list.append(entry);
    }
    return list;
  }

  function profileCard(card, member, profile, base) {
    const labels = U.node('div', undefined, 'control-actions');
    if (member.in_directory) labels.append(U.link('查看／编辑画像', base+'member/'+member.id));
    labels.append(U.node('span', profile.learning ? '正在学习' : '学习未开启', 'muted'));
    card.append(labels);
    if (member.aliases.length) card.append(U.node('p', '别名 · '+member.aliases.join('、')));
    if (profile.bio) card.append(U.node('h3', '人工底稿'), U.node('p', profile.bio));
    card.append(U.node('h3', '动态画像 · 生效 '+member.facts+' / '+profile.capacity+' 条'),
      U.node('p',profileUsage(member),'muted'));
    if (profile.active.length) card.append(factList(profile.active));
    else U.empty(card, '暂无已生效的动态信息。');
    card.append(U.node('h3','历史画像'));
    if (profile.history_summary) card.append(U.node('p',profile.history_summary));
    if (profile.history.length) {
      const details = U.node('details');
      details.append(U.node('summary','查看 '+profile.history.length+' 条归档信息'),factList(profile.history));
      card.append(details);
    } else if (!profile.history_summary) U.empty(card, '暂无历史画像。');
  }

  async function render(root, data, route, token) {
    const gid = route.group, uid = route.member;
    if (uid !== undefined && !/^[1-9][0-9]{0,18}$/.test(uid)) {
      U.empty(root,'无效的成员编号。');
      return;
    }
    const base = '#group/'+gid+'/', path = 'groups/'+gid+'/memories';
    const query = {member_query:'', member_offset:0, query:'', category:'', offset:0};
    if (uid) query.member = uid;
    let sequence = 0, timer;
    const load = async () => {
      const requestId = ++sequence;
      const result = await U.api(path+'?'+new URLSearchParams(query));
      if (!U.live(token) || sequence !== requestId || result.group_id !== gid || (result.member?.id || '') !== (uid || '')) return;
      return result;
    };
    const first = await load();
    if (!first) return;
    const member = first.member;
    const head = U.node('div', undefined, 'memory-heading');
    const label = member ? member.name+' · QQ '+member.id : '全群记忆';
    head.append(U.node('h2', label), U.link(member?'返回本群记忆':'管理群成员',base+(member?'memories':'members')));
    const note = U.node('p',member
      ? '画像属于这位成员。短期摘要和长期记忆来自该成员参与的群聊，其中也包含其他人的发言。'
      : '画像按成员保存。短期摘要和长期记忆由群内聊天生成，点成员可以查看关联记录。','muted');
    const jump = U.node('div',undefined,'memory-jump');
    const profiles = U.card('成员画像'), short = U.card('短期摘要'), long = U.card('长期记忆');
    profiles.classList.add('memory-profiles');
    short.classList.add('memory-short');
    long.classList.add('memory-long');
    for (const [card, title] of [
      [profiles, member?'动态画像 · '+first.profile.active.length+' 条':'已有画像 · '+first.members.profile_count+' 人'],
      [short, '短期摘要 · '+first.short.segments.length+' 段'],[long,'长期记忆 · '+first.long.total+' 条']
    ]) {
      card.tabIndex = -1;
      jump.append(U.button(title,()=>{card.focus({preventScroll:true});card.scrollIntoView({block:'start'});}));
    }
    const view = U.node('section',undefined,'memory-view');
    view.append(head,note,jump,profiles,short,long);
    root.replaceChildren(view);
    const memberInput = searchBox('搜索昵称、名片、别名或 QQ 号',100);
    const memberList = U.node('div',undefined,'memory-directory');
    const memberPages = U.node('div',undefined,'control-actions');
    const memberTotal = U.node('span',undefined,'muted');
    const longInput = searchBox('搜索长期记忆',80);
    const select = U.node('select',undefined,'workspace-select');
    select.setAttribute('aria-label','筛选记忆类别');
    for (const [value,text] of Object.entries({'':'所有类别',...categories})) {
      const option = U.node('option',text);
      option.value = value;
      select.append(option);
    }
    const longList = U.node('div'), longPages = U.node('div',undefined,'control-actions');
    const longTotal = U.node('p',undefined,'muted');

    function describe(item) {
      return [statuses[item.status], item.conflict && item.status==='active' ? '存在分歧，待核对' : '',
        item.pinned?'已置顶':'', '版本 '+item.version, '可信度 '+Math.round(item.confidence*100)+'%',
        '重要度 '+Math.round(item.importance*100)+'%', item.expires_at?'截止 '+U.stamp(item.expires_at):''].filter(Boolean).join(' · ');
    }

    async function history(item) {
      const response = await U.api(path+'/'+item.id+'/history');
      if (!U.live(token)) return;
      const dialog = U.dialog('版本历史 · '+item.topic);
      for (const version of response.versions) {
        const entry = U.node('article',undefined,'memory-segment');
        entry.append(U.node('strong',describe(version)), U.node('p',version.topic+' · '+version.summary),
          U.node('small',U.stamp(version.updated_at),'muted'));
        dialog.body.append(entry);
      }
    }

    async function review(item, action) {
      const prompt = {
        confirm:'确认当前内容并采用此版本？同一条记忆中其他待核对的说法会关闭。',
        invalidate:'将这条记忆设为失效？之后不再自动引用，历史版本仍然保留。'
      }[action];
      if (prompt && !window.confirm(item.topic+'\n'+prompt)) return;
      await U.api(path+'/'+item.id+'/review', {action, version:item.version});
      if (!U.live(token)) return;
      await update({});
      U.notice('长期记忆已更新。');
    }

    function entryRow(item) {
      const row = U.row(item.topic,item.category_label+' · '+item.time_range);
      row.main.append(U.node('strong',describe(item)),U.node('p',item.summary),
        U.node('p','访问 '+item.access_count+' 次'+(item.last_accessed_at?' · 上次访问 '+U.stamp(item.last_accessed_at):'')+
          ' · 支持证据 '+item.support_count+' 条','muted'));
      const roles = Object.entries(item.roles||{}).map(([role, detail])=>
        role+' '+detail.count+' 人'+(detail.names.length?'（'+detail.names.join('、')+'）':''));
      const selected = item.member_roles || [];
      row.main.append(U.node('p',['来源分段 '+(item.source_count||0)+' 人',
        ...(roles.length?roles:['暂无明确参与信息']),
        member?'该成员 · '+(selected.length?selected.join('、'):'仅出现在来源分段'):''
      ].filter(Boolean).join(' · '),'muted'));
      if (item.participants.length) row.main.append(U.node('small','摘要提及 · '+item.participants.join('、'),'muted'));
      row.actions.append(U.button('版本历史',()=>history(item)),
        U.button(item.pinned?'取消置顶':'置顶',()=>review(item,item.pinned?'unpin':'pin')),
        U.button('确认',()=>review(item,'confirm')));
      if (item.status!=='invalid') row.actions.append(U.button('设为失效',()=>review(item,'invalidate'),{danger:true}));
      return row.element;
    }

    function results(result) {
      if (!result) return;
      if (!member) {
        const members = result.members;
        memberTotal.textContent = '共 '+members.total+' 人';
        memberList.replaceChildren();
        for (const person of members.items) {
          const link = U.link('',base+'memories/'+person.id,'memory-person');
          link.append(U.node('strong',person.name), U.node('small','QQ '+person.id,'muted'),
            U.node('span', (person.has_profile?'动态 '+person.facts+' · 归档 '+person.history_count:'暂无画像')+
              ' · 短期 '+person.short_count+' · 长期 '+person.long_count));
          memberList.append(link);
        }
        if (!members.items.length) U.empty(memberList,'没有匹配的成员，可在“成员与画像”刷新成员目录。');
        pages(memberPages,query.member_offset,members.total,12,start=>update({member_offset:start}));
      }
      const stored = result.long;
      longTotal.textContent = '群内共享 · '+stored.total+' 条'+(member?' · 按来源关联，可能包含更早的群聊内容':'');
      if (stored.stats) {
        const s = stored.stats;
        longTotal.append(U.node('br'), '已用 '+s.total+' / '+stored.max_items+' 条 · 24 小时内到期 '+s.expiring+' 条',
          U.node('br'), '向量索引 '+s.indexed+' / '+s.active+' 条有效记忆'+(s.coverage==null?'':' · 覆盖 '+s.coverage+'%'));
      }
      longList.replaceChildren();
      for (const item of stored.items) longList.append(entryRow(item));
      if (!stored.items.length) U.empty(longList,query.query||query.category?'没有匹配的长期记忆。':member?'暂无关联的长期记忆。':'本群暂无长期记忆。');
      pages(longPages,query.offset,stored.total,30,start=>update({offset:start}));
    }
    async function update(changes) {
      Object.assign(query,changes);
      results(await load());
    }
    function search() {
      clearTimeout(timer);
      return update({member_query:memberInput.value.trim(), member_offset:0, query:longInput.value.trim(), category:select.value, offset:0});
    }
    function queueSearch() {
      clearTimeout(timer);
      timer = setTimeout(()=>{if (U.live(token)) search().catch(e=>{if (U.live(token)) U.notice(e.message,true);});},250);
    }
    if (member) profileCard(profiles,member,first.profile,base);
    else {
      const toolbar = U.node('div',undefined,'workspace-toolbar');
      toolbar.append(memberInput,memberTotal);
      memberInput.oninput = queueSearch;
      profiles.append(U.node('p','每人最多 '+first.members.capacity+' 条动态画像 · '+profileUsage(first.members),'muted'),
        toolbar,memberList,memberPages);
    }
    const s = first.short;
    short.append(U.node('p','群内共享 · 最近 '+s.ttl_hours+' 小时内的有效分段 · 北京时间','muted'));
    short.append(U.node('p','2 小时内到期 '+s.expiring+' 段','muted'));
    if (s.backlog) {
      const b = s.backlog;
      short.append(U.node('p','窗口外待压缩 '+b.pending+' 条 · 等待重试 '+b.retry_batches+' 批（'+b.retry_rows+
        ' 条） · 2 小时内到期待处理 '+b.urgent+' 条','muted'));
      if (s.error) {
        const reasons = {invalid_json:'服务返回的 JSON 无效',invalid_response:'服务返回格式有误',
          timeout:'服务超时',provider_error:'服务调用失败',unknown:'未识别的错误'};
        short.append(U.node('p','最近压缩失败 · '+(reasons[s.error]||'摘要未通过校验'),'error-message'));
      }
    }
    if (s.summary) short.append(U.node('p',s.summary,'profile-history-summary'));
    if (!s.segments.length) U.empty(short,member?'暂无关联的短期摘要。':'本群暂无有效的短期摘要。');
    for (const seg of [...s.segments].reverse()) {
      const entry = U.node('article',undefined,'memory-segment');
      entry.append(U.node('small',U.stamp(seg.start_at)+' 至 '+U.stamp(seg.end_at),'muted'),U.node('p',seg.text));
      if (seg.participants.length) entry.append(U.node('small','来源分段中的成员 · '+seg.participants.join('、'),'muted'));
      short.append(entry);
    }
    const toolbar = U.node('div',undefined,'workspace-toolbar');
    longInput.oninput = queueSearch;
    select.onchange = queueSearch;
    toolbar.append(longInput,select,U.button('搜索',search));
    if (!member) {
      const test = U.node('details'), question = searchBox('输入测试问题',256);
      const testBar = U.node('div',undefined,'workspace-toolbar'), output = U.node('div');
      output.setAttribute('aria-live','polite');
      testBar.append(question,U.button('测试召回', async()=>{
        const query = question.value.trim();
        if (!query) {question.focus();return;}
        output.replaceChildren();
        const result = await U.api(path+'/preview',{query});
        if (!U.live(token) || query!==question.value.trim()) return;
        output.append(U.node('p',(result.used_vectors?'向量和关键词':'关键词')+' · 命中 '+result.count+' 条','muted'));
        for (const line of result.text.split('\n')) if (line) output.append(U.node('p',line));
      }));
      question.oninput = ()=>output.replaceChildren();
      test.append(U.node('summary','本群召回测试'),U.node('p','只查本群本地记忆，不保存问题或增加访问次数。模型或索引不可用时使用关键词。','muted'),testBar,output);
      long.append(test);
    }
    long.append(longTotal,toolbar,longList,longPages);
    results(first);
  }
  return {render};
})();
