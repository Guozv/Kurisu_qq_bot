"use strict";
window.KurisuGeminiMail=async function(root){
 const U=window.KurisuUI,token=U.state.generation;
 const api=async(path='',body)=>(await request('/api/gemini-mail'+path,body===undefined?{}:{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})).json();
 const data=await api();if(!root.isConnected||!U.live(token))return;
 const c=U.card('Gemini 邮件转发','Gemini 邮件全文分段发送；其他 Gmail 邮件继续使用原有筛选和摘要规则。两个开关分别生效。');root.append(c);
 const form=U.node('form',undefined,'workspace-form'),sender=U.field(form,'Gemini 发件邮箱（可从样例选择）','sender',data.config.sender,'email'),prefix=U.field(form,'邮件主题前缀','prefix',data.config.prefix);
 const enabled=U.select(form,'Gemini 转发开关','enabled',[['false','关闭'],['true','开启']],String(data.config.enabled));
 const save=U.node('button','保存规则','button button-primary');save.type='submit';form.append(save);form.onsubmit=async e=>{e.preventDefault();save.disabled=true;try{await api('/config',{enabled:enabled.value==='true',sender:sender.value.trim(),prefix:prefix.value.trim()});U.notice('规则已保存，新开启时只转发之后的新邮件。');await U.reload();}catch(error){U.notice(error.message,true);}finally{save.disabled=false;}};c.append(form);
 c.append(U.node('p','Gemini 收信状态：'+(data.health.status==='ok'?'正常':data.health.error||'等待检查')+' · 最近检查 '+U.stamp(data.health.at),'directory-state'));
 c.append(U.button('读取最近七天的样例邮件',async()=>{await api('/refresh',{id:crypto.randomUUID()});U.notice('已安排读取匹配主题的样例，通常一分钟内完成；读取不会发送 QQ。');}),U.button('刷新状态与列表',()=>U.reload()));
 for(const item of data.requests.slice(0,1))c.append(U.node('p','样例读取：'+({queued:'等待处理',running:'读取中',done:'已完成',failed:'失败，请重试'}[item.state]||item.state),'muted'));
 c.append(U.node('p','给 Gemini 的邮件要求：主题以 '+data.config.prefix+' 开头，正文包含完整结果；图片作为附件或内嵌图片发送，其他文件附链接。','scope-notice'));
 for(const mail of data.messages){const row=U.row(mail.subject,mail.sender+' · '+U.stamp(mail.stamp));row.actions.append(U.button('选用此发件人',()=>{sender.value=mail.sender;sender.focus();U.notice('发件人已填入，请保存规则。');}),U.button('全文预览',async()=>{const value=await api('/messages/'+encodeURIComponent(mail.id));if(!U.live(token))return;const d=U.dialog('邮件全文');d.body.append(U.node('pre',value.text||'（无文字正文）','preview-text'),U.node('p','邮件图片 '+JSON.parse(value.images).length+' 张；'+JSON.parse(value.warnings).join('；'),'muted'));}),U.button('补发到我的 QQ',async()=>{if(!confirm('将此邮件完整发送到主人 QQ？已发送分段不会重复发送。'))return;const result=await api('/messages/'+encodeURIComponent(mail.id)+'/send',{confirmed:true});U.notice(result.message);await U.reload();}));c.append(row.element);}
 if(!data.messages.length)U.empty(c,'还没有样例。先保存主题前缀，再点击读取；也可以直接填写发件邮箱。');
 const records=U.card('投递记录','正文与图片分别记录；结果待核对时不会自动重发。');for(const item of data.deliveries){const row=U.row(({pending:'待发送',sending:'发送中',sent:'已发送',failed:'失败',uncertain:'待核对',cancelled:'已取消',expired:'已过期'})[item.status]||item.status,U.stamp(item.created_at));row.main.append(U.node('p',item.dedupe_key.includes(':image:')?'图片':item.dedupe_key.includes(':source')?'原邮件入口':'正文分段','muted'));if(item.last_error)row.main.append(U.node('p',item.last_error,'error-message'));records.append(row.element);}root.append(records);
};
