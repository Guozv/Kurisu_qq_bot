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

const origins = {owner:'主人确认', self:'本人表述', observed:'互动观察', reported:'转述', evidenced:'来源已核对',
    uncertain:'尚未证实', meme:'玩笑和梗', suggestion:'建议', legacy:'旧记录'};
  const phases = {proposed:'提议中', confirmed:'已确认', disputed:'有分歧', cancelled:'已取消', completed:'已结束', expired:'已失效'};
  const eventLine = event => !event ? '' : [phases[event.state],event.session,event.date,event.time,event.place].filter(Boolean).join(' · ');
  const ref = ({id,version})=>({id,version});

  function overview(box, q) {
    const percent = v=>v==null?'暂无样本':v+'%';
    const cells = U.node('dl',undefined,'hybrid-metrics memory-metrics');
    for (const [name,value,note] of [
      ['处理消息',q.processed,'按来源消息去重'],
      ['新建 / 更新',q.new+' / '+q.updated,'另有 '+q.corrected+' 次更正'],
      ['首次入库率',percent(q.first_rate),'排除 '+q.discarded+' 条 · 去重 '+q.duplicate+' 条'],
      ['召回命中率',percent(q.hit_rate),q.hits+' 次命中 / '+q.queries+' 次查询'],
      ['每百条模型调用',q.calls_per_100??'—','合计 '+q.calls+' 次'],
      ['每百条 token',q.tokens_per_100??'—',q.usage+' 次上报用量']
    ]) {
      const cell=U.node('div');
      cell.append(U.node('dt',name),U.node('dd',String(value)),U.node('small',note,'muted'));
      cells.append(cell);
    }
    box.append(cells);
    const health = U.node('div',undefined,'memory-health');
    health.append(U.badge('待核对 '+q.waiting+' 条',false,q.waiting>0),
      U.badge('纠错建议 '+q.reviews+' 条',false,q.reviews>0),
      U.badge('待补证 '+q.pending+' 条',false,q.pending>0),
      U.badge('两小时内到期 '+q.urgent+' 条',false,q.urgent>0));
    box.append(health,U.node('p','所选时段内，重新定位证据 '+q.realigned+' 条，重试找回 '+q.recovered+
      ' 条，重试耗尽 '+q.exhausted+' 条，到期未恢复 '+q.expired+' 条。','muted'));
    const more=U.node('details');
    more.append(U.node('summary','统计口径与人工整理记录'),
      U.node('p','按北京时间自然日汇总。状态标签为当前值。首次入库率按候选计算，召回命中表示向模型提供了相关记忆，不能代表回答正确。'),
      U.node('p','每百条按去重后的已处理消息计算，含短期压缩、提取和修复的实际调用。缺少任一次用量时不估算 token。'),
      U.node('p','产生待核对项 '+q.disputed+' 条 · 直接纠错 '+q.feedback+' 次 · 收到建议 '+q.suggestion+' 条 · 采纳 '+q.approved+
        ' 条 · 编辑 '+q.manual_edit+' 次 · 合并 '+q.manual_merge+' 次 · 拆分 '+q.manual_split+' 次'));
    box.append(more);
  }

  function centerView(host, path, gid, token, history, review, refresh) {
    const panelNames = [['overview','质量概览'],['topics','近期话题'],['events','事件时间线'],['conflicts','待核对'],['traces','回复依据']];
    const nav=U.node('div',undefined,'segmented memory-panels'), content=U.node('div'), paging=U.node('div',undefined,'control-actions');
    const bar=U.node('div',undefined,'memory-heading');
    const range=U.node('select',undefined,'workspace-select');
    for (const [value,label] of [['1','今天'],['7','近 7 天'],['30','近 30 天']]) range.append(new Option(label,value));
    range.value='7';
    range.setAttribute('aria-label','统计时段');
    let panel='overview', offset=0, serial=0;
    const controls=U.node('div',undefined,'control-actions');
    controls.append(range,U.button('刷新',()=>show(panel,offset)));
    bar.append(nav,controls);
    content.setAttribute('aria-live','polite');
    host.append(bar,content,paging);

    async function decide(entry,approve) {
      if (!U.live(token)) return;
      if (approve && !window.confirm('采纳「'+entry.reason+'」并更正「'+entry.item.topic+'」？')) return;
      await U.api(path+'/feedback',{id:entry.record,approve});
      if (U.live(token)) await refresh(approve?'已采纳建议。':'已忽略建议。');
    }

    function paint(data) {
      content.replaceChildren();
      paging.replaceChildren();
      if (panel==='overview') return overview(content,data.quality);
      const descriptions = {
        topics:'仅显示最近 24 小时内尚有效的摘要分段。每项人数按该段统计，同一话题可能跨段出现。',
        events:'按最近更新时间排列。日期和地点来自对应版本，失效记录只供查阅。',
        conflicts:'本人或主人无法直接更正的说法会列在这里。仅采纳核实过的建议。',
        traces:'近 7 天已送达的回复。这里只列出当时提供给模型的资料，不保存聊天原文，也不代表模型采用了每一条。'
      };
      content.append(U.node('p',descriptions[panel],'muted'));
      for (const row of data.items) {
        const entry=U.node('article',undefined,'memory-segment');
        const actions=U.node('div',undefined,'control-actions');
        const line=(text,cls)=>entry.append(U.node('p',text,cls));
        if (panel==='topics') {
          entry.append(U.node('strong',row.title));
          line(U.stamp(row.at)+' · '+row.people+' 人 · '+row.count+' 条消息','muted');
        } else if (panel==='events') {
          entry.append(U.node('strong',row.topic+' · '+(eventLine(row.event)||statuses[row.status])));
          line(row.summary);
          line('更新于 '+U.stamp(row.updated_at)+' · '+(origins[row.origin]||'旧记录')+' · 版本 '+row.version,'muted');
          actions.append(U.button('查看变更',()=>history(row)));
        } else if (panel==='conflicts') {
          const item=row.item;
          entry.append(U.node('strong',item.topic+' · '+(row.reason||'待核对说法')));
          if (row.original) line('当前记录 · '+row.original.summary,'muted');
          line((row.type==='suggestion'?'当前记录 · ':'候选记录 · ')+item.summary);
          line(U.stamp(row.at)+' · 版本 '+item.version,'muted');
          if (row.type==='suggestion') {
            if (row.stale) line('原记录已变化，请按当前版本重新核对。','error-message');
            actions.append(U.button('采纳建议',()=>decide(row,true),{primary:true,disabled:row.stale}),
              U.button('忽略建议',()=>decide(row,false)));
          } else {
            actions.append(U.button('采用这条',()=>review(item,'confirm'),{primary:true}),
              U.button('排除这条',()=>review(item,'invalidate'),{danger:true}));
          }
          actions.append(U.button('核对历史',()=>history(row.original||item)));
        } else {
          entry.append(U.node('strong',U.stamp(row.at)));
          if (row.profiles.length) line('成员画像 · '+row.profiles.map(p=>p.name+'（版本 '+p.revision+'）').join('、'));
          if (row.short_at) line('短期摘要 · '+U.stamp(row.short_at));
          for (const info of row.refs) {
            const b=U.button(info.method+' · '+info.topic+' · 版本 '+info.version+(info.current?'':'（已有新版）'),()=>history(info));
            actions.append(b);
          }
          if (!row.profiles.length && !row.short_at && !row.refs.length) line('当时提供的记忆已删除。','muted');
        }
        if (actions.children.length) entry.append(actions);
        content.append(entry);
      }
      if (!data.total) U.empty(content,'当前没有相关记录。');
      pages(paging,data.offset,data.total,data.size,start=>show(panel,start));
    }
    async function show(next=panel,start=offset) {
      const id=++serial;
      panel=next;
      offset=start;
      range.hidden=panel!=='overview';
      for (const b of nav.children) b.setAttribute('aria-pressed',String(b.dataset.tab===panel));
      content.replaceChildren(U.node('p','正在读取本群记忆…','muted'));
      paging.replaceChildren();
      try {
        const data=await U.api(path+'/center?'+new URLSearchParams({panel,offset,days:range.value}));
        if (!U.live(token) || id!==serial || data.group_id!==gid || data.panel!==panel) return;
        if (offset && !data.items?.length) return show(panel,0);
        paint(data);
      } catch (error) {
        if (U.live(token) && id===serial) content.replaceChildren(U.node('p',error.message||'暂时无法加载，请刷新重试。','error-message'));
      }
    }
    range.onchange=()=>show('overview',0);
    for (const [key,label] of panelNames) {
      const b=U.button(label,()=>show(key,0));
      b.dataset.tab=key;
      nav.append(b);
    }
    return show;
  }

  function editor(action,item,second,path,token,refresh) {
    if (!U.live(token)) return;
    const label = {edit:'编辑',merge:'合并',split:'拆分'}[action];
    const dialog=U.dialog(label+'记忆 · '+item.topic);
    dialog.body.append(U.node('p','保留版本历史和原有清除关联。保存后的内容标为主人确认，原自动证据不再作为新内容的依据。','muted'));
    if (second) dialog.body.append(U.node('p','将「'+second.topic+'」并入此条。第二条保存为已失效，可在版本历史中核对。'));
    function draft(text,row) {
      const group=U.node('div',undefined,'memory-editor');
      group.append(U.node('strong',text));
      const topic=U.field(group,'主题','topic',row.topic), category=U.select(group,'分类','category',Object.entries(categories),row.category);
      const summary=U.field(group,'正文','summary',row.summary,'textarea');
      summary.rows=4;
      topic.maxLength=60;
      summary.maxLength=360;
      dialog.body.append(group);
      return ()=>{
        if (!topic.value.trim() || !summary.value.trim() || summary.value.length>360) {
          throw new Error('请完整填写主题和正文，每条正文最多 360 字。');
        }
        return {topic:topic.value.trim(),category:category.value,summary:summary.value.trim()};
      };
    }
    const primary=draft(action==='split'?'保留条目':'保存内容',
      second?{...item,summary:item.summary+'\n'+second.summary}:item);
    const extra=action==='split'?draft('新条目',{topic:'',category:item.category,summary:''}):null;
    dialog.footer.append(U.button('保存'+label,async()=>{
      if (!U.live(token) || !dialog.element.open) return;
      try {
        const payload={action,item:ref(item),fields:primary()};
        if (second) payload.other=ref(second);
        if (extra) payload.other=extra();
        await U.api(path+'/curate',payload);
      } catch(e) {
        dialog.error.textContent=e.message;
        return;
      }
      dialog.element.close();
      if (U.live(token)) await refresh('已'+label+'记忆。');
    },{primary:true}));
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
    const center = member?null:U.card('记忆中心');
    view.append(head,note,jump);
    if (center) {center.classList.add('memory-center');view.append(center);}
    view.append(profiles,short,long);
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

    let combine, lastResult, previewId=0;
    const mergeBar=U.node('div',undefined,'memory-merge');
    const testOutput=U.node('div');
    const centerLoad=center?centerView(center,path,gid,token,history,review,refresh):null;
    async function refresh(message) {
      if (!U.live(token)) return;
      combine=null;
      previewId++;
      testOutput.replaceChildren();
      await Promise.all([update({}),centerLoad?.()]);
      if (U.live(token)) U.notice(message);
    }

    function describe(item) {
      return [statuses[item.status], item.conflict && item.status==='active' ? '存在分歧，待核对' : '',
        origins[item.origin]||'旧记录', item.pinned?'已置顶':'', '版本 '+item.version, '可信度 '+Math.round(item.confidence*100)+'%',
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
      await refresh('长期记忆已更新。');
    }

    async function remove(item) {
      if (!U.live(token) || !window.confirm('彻底删除「'+item.topic+'」及其版本历史？删除后不可恢复。')) return;
      await request('/api/workspace/'+path+'/'+item.id+'?version='+item.version,{method:'DELETE'});
      if (U.live(token)) await refresh('已删除该条记忆。');
    }

    function entryRow(item) {
      const row = U.row(item.topic,item.category_label+' · '+item.time_range);
      row.main.append(U.node('strong',describe(item)),U.node('p',item.summary),
        U.node('p','访问 '+item.access_count+' 次'+(item.last_accessed_at?' · 上次访问 '+U.stamp(item.last_accessed_at):'')+
          ' · 支持证据 '+item.support_count+' 条','muted'));
      if (item.event) row.main.append(U.badge(eventLine(item.event),item.event.state==='confirmed',item.conflict));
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
      if (!member) {
        const edit=U.node('details',undefined,'memory-edit');
        const actions=U.node('div',undefined,'control-actions');
        if (item.status==='active' && !item.conflict && !item.parent_id) {
          actions.append(U.button('编辑',()=>editor('edit',item,null,path,token,refresh)),
            U.button('拆分',()=>editor('split',item,null,path,token,refresh)));
          if (!combine) actions.append(U.button('合并',()=>{
            combine=item;
            results(lastResult);
            mergeBar.scrollIntoView({block:'nearest'});
          }));
          else if (item.id!==combine.id && !item.pinned) {
            row.actions.prepend(U.button('并入所选记忆',()=>editor('merge',combine,item,path,token,refresh),{primary:true}));
          }
        }
        actions.append(U.button('删除',()=>remove(item),{danger:true}));
        edit.append(U.node('summary',actions.children.length>1?'编辑与整理':'删除选项'),actions);
        row.main.append(edit);
      }
      return row.element;
    }

    function results(result) {
      if (!result) return;
      lastResult=result;
      jump.children[1].textContent='短期摘要 · '+result.short.segments.length+' 段';
      jump.children[2].textContent='长期记忆 · '+result.long.total+' 条'+(query.query||query.category?'（筛选）':'');
      paintShort(result.short);
      mergeBar.replaceChildren();
      if (combine) mergeBar.append(U.node('strong','保留「'+combine.topic+'」 · 可用搜索和翻页选择另一条未置顶的有效记忆'),
        U.button('取消合并',()=>{combine=null;results(lastResult);}));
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
      const data=await load();
      if (data && query.offset && !data.long.items.length) return update({offset:0});
      results(data);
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
    function paintShort(s) {
      short.replaceChildren(U.node('h2','短期摘要'));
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
    }
    const toolbar = U.node('div',undefined,'workspace-toolbar');
    longInput.oninput = queueSearch;
    select.onchange = queueSearch;
    toolbar.append(longInput,select,U.button('搜索',search));
    if (!member) {
      const test = U.node('details'), question = searchBox('输入测试问题',256);
      const testBar = U.node('div',undefined,'workspace-toolbar'), output = testOutput;
      output.setAttribute('aria-live','polite');
      testBar.append(question,U.button('测试召回', async()=>{
        const query = question.value.trim();
        if (!query) {question.focus();return;}
        const id=++previewId;
        output.replaceChildren();
        const result = await U.api(path+'/preview',{query});
        if (id!==previewId || !U.live(token) || query!==question.value.trim()) return;
        output.append(U.node('p',(result.used_vectors?'向量和关键词':'关键词')+' · 命中 '+result.count+' 条','muted'));
        for (const line of result.text.split('\n')) if (line) output.append(U.node('p',line));
      }));
      question.oninput = ()=>{previewId++;output.replaceChildren();};
      test.append(U.node('summary','本群召回测试'),U.node('p','只查本群本地记忆，不保存问题或增加访问次数。模型或索引不可用时使用关键词。','muted'),testBar,output);
      long.append(test);
    }
    long.append(longTotal,toolbar,mergeBar,longList,longPages);
    results(first);
    if (centerLoad) await centerLoad();
  }
  return {render};
})();
