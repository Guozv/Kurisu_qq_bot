"use strict";
window.KurisuGeminiLogin=async function(root){
 const U=window.KurisuUI,c=U.card('Gemini 登录验证','请在下方浏览器中自行登录 Google，并打开 Agent 和 Activity。当前转发尚未启用。');root.append(c);
 const image=U.node('img');image.alt='服务器 Gemini 浏览器';image.style.width='100%';image.style.border='1px solid var(--line)';c.append(image);
 let busy=false,url;
 async function refresh(){if(busy||!image.isConnected||!authenticated)return;busy=true;try{const r=await request('/api/gemini-login/screen');const next=URL.createObjectURL(await r.blob());image.src=next;if(url)URL.revokeObjectURL(url);url=next;}catch(e){U.notice(e.message,true);}finally{busy=false;}}
 async function input(body){await request('/api/gemini-login/input',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});await refresh();}
 image.onclick=event=>{const rect=image.getBoundingClientRect();input({action:'click',x:Math.round((event.clientX-rect.left)*1280/rect.width),y:Math.round((event.clientY-rect.top)*900/rect.height)}).catch(e=>U.notice(e.message,true));};
 const form=U.node('form',undefined,'workspace-form'),text=U.field(form,'发送到当前选中的输入框（密码不回显）','browser_text','','password');text.autocomplete='off';
 const send=U.node('button','输入文字','button button-primary');send.type='submit';form.append(send);form.onsubmit=async event=>{event.preventDefault();const value=text.value;text.value='';send.disabled=true;try{await input({action:'text',text:value});}catch(e){U.notice(e.message,true);}finally{send.disabled=false;}};c.append(form);
 const actions=U.node('div',undefined,'control-actions');for(const key of ['Enter','Tab','Backspace','Control+A','Escape'])actions.append(U.button(key,()=>input({action:'key',text:key})));for(const [direction,label] of [['up','上滚'],['down','下滚']])actions.append(U.button(label,()=>input({action:'scroll',text:direction})));actions.append(U.button('刷新画面',refresh));c.append(actions);await refresh();
 const timer=setInterval(()=>{if(!image.isConnected||!authenticated){clearInterval(timer);if(url)URL.revokeObjectURL(url);}else refresh();},2500);
};
