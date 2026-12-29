"use strict";
window.KurisuDevices=(()=>{
  const U=window.KurisuUI;
  async function render(root,live){
    const data=await U.api('devices');
    if(!live())return;
    const panel=U.card('登录设备',data.remembered?'当前设备已记住登录，到期后需要重新输入密码。':'当前仅使用 12 小时的临时会话。可在登录时勾选「记住登录 30 天」。');
    async function revoke(device,label){
      if(!confirm('确定'+label+'？需要重新输入管理密码才能再次登录。'))return;
      const reply=await U.api('devices/revoke',{device,confirmed:true});
      if(reply.signed_out){showLogin();return;}
      if(live())await render(root,live);
    }
    panel.append(U.node('p','这里只列出选择了记住登录的设备。时间均为北京时间。退出全部设备也会使临时会话失效。','muted'));
    if(!data.devices.length)U.empty(panel,'暂无记住登录的设备。');
    for(const d of data.devices){
      const r=U.row(d.agent+(d.current?' · 本机':''),'首次登录 '+U.stamp(d.created)+' · 最近使用 '+U.stamp(d.last_seen)+' · 到期 '+U.stamp(d.expires));
      r.actions.append(U.button(d.current?'退出本机':'撤销设备',()=>revoke(d.id,'退出 '+d.agent),{danger:true}));
      panel.append(r.element);
    }
    panel.append(U.button('退出全部设备',()=>revoke('all','退出全部设备'),{danger:true}));
    root.replaceChildren(panel);
  }
  return {render};
})();
