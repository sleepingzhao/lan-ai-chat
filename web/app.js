"use strict";
const $ = id => document.getElementById(id);
const node = (tag, text, cls="") => {
  const n = document.createElement(tag);
  n.className = cls;
  if (text != null) n.textContent = text;
  return n;
};
const storedAccounts=()=>JSON.parse(localStorage.getItem("lanRooms") || "[]");
let accounts=storedAccounts(), activeCode, codeDeadline, codeTimer, lanAddress, closingRoom;
let me, loading, timer, retry, online=false, seen=new Map(), lastMembers="";
let view="all", members=[], removing, pairing, sending=false, mentionIndex=0;
const clock = t => new Date(t*1000).toLocaleTimeString("zh-CN",{hour12:false});
function toast(message) {
  $("notice").textContent=message;
  $("notice").hidden=false;
  clearTimeout(timer);
  timer=setTimeout(()=>{$("notice").hidden=true;},3500);
}
async function api(path, body={}, identity=me) {
  const headers={"Content-Type":"application/json"};
  if(identity) headers.Authorization="Bearer "+identity.token;
  const controller=new AbortController(), timeout=setTimeout(()=>controller.abort(),7000);
  try {
    const response=await fetch("/"+path,{method:"POST",headers,body:JSON.stringify(body),
      signal:controller.signal,redirect:"error"});
    if(!response.ok) {
      const errors={401:"房间已解散或成员身份已失效",403:"当前身份无法执行此操作",409:"名称已被使用，请换一个",400:"请检查输入内容或接收人",429:"尝试次数过多，请稍后再试"};
      if(path==="join") errors[403]="邀请无效、已使用或已过期";
      if(path==="login") errors[403]="登录码无效、已使用或已过期，请重新生成";
      if(path==="dissolve") errors[400]="房间名称或身份不匹配，请重新确认";
      throw Object.assign(new Error(errors[response.status] || "服务异常 "+response.status),{status:response.status});
    }
    return await response.json();
  } catch(e) {
    if(e.name==="AbortError" || e.name==="TypeError") throw new Error("连接失败，请检查聊天室服务");
    throw e;
  } finally {clearTimeout(timeout);}
}
function openModal(mode) {
  $("formError").textContent="";
  for(const id of ["createForm","joinForm","loginForm","syncPanel","dissolveForm","inviteForm","bindForm","unpairForm","share"]) $(id).hidden=mode!==id;
  $("tabs").hidden=!["createForm","joinForm","loginForm"].includes(mode);
  $("createTab").classList.toggle("active",mode==="createForm");
  $("joinTab").classList.toggle("active",mode==="joinForm");
  $("loginTab").classList.toggle("active",mode==="loginForm");
  if(!$("modal").open) $("modal").showModal();
  $(( {createForm:"room",joinForm:"ticket",loginForm:"loginInput",syncPanel:"generate",dissolveForm:"confirmName",inviteForm:"guest",bindForm:"agent",unpairForm:"close",share:"phrase"} )[mode]).focus();
}
$("add").onclick=$("new").onclick=$("createTab").onclick=()=>openModal("createForm");
$("enter").onclick=$("joinTab").onclick=()=>openModal("joinForm");
$("login").onclick=$("loginTab").onclick=()=>openModal("loginForm");
$("invite").onclick=()=>openModal("inviteForm");
$("bind").onclick=()=>{
  $("agent").value=members.some(m=>m.parent_id===me.member_id)?"":"Codex";
  openModal("bindForm");
};
$("close").onclick=()=>$("modal").close();
$("modal").onclose=()=>{
  pairing=closingRoom=null;
  $("phrase").value=$("loginInput").value=$("confirmName").value="";
  hideCode();
};
function submit(id, action) {
  $(id).onsubmit=async e=>{
    e.preventDefault();
    const button=$(id).querySelector("button");
    if(button.disabled) return;
    button.disabled=true;
    try {await action();} catch(e) {$("formError").textContent=e.message;}
    finally {button.disabled=false;}
  };
}
function read(id) {
  const s=$(id).value.trim();
  if(!s || /[\r\n]/.test(s)) throw new Error("请输入有效的名称");
  if(id!=="room" && /[/@]/.test(s)) throw new Error("名称不能包含 / 或 @");
  return s;
}
function save(person) {
  accounts=storedAccounts().filter(p=>p.member_id!==person.member_id);
  accounts.push(person);
  localStorage.setItem("lanRooms", JSON.stringify(accounts));
  $("modal").close();
  select(person);
}
function roomPicker(){
  const options=accounts.map(p=>new Option(p.room_name+" · "+p.name,p.member_id));
  if(!me) options.unshift(new Option("选择已有房间",""));
  $("rooms").replaceChildren(...options);
  $("rooms").hidden=options.length<2;
  $("rooms").value=me?.member_id||"";
}
function leaveRoom(message, dissolved=false) {
  const old=me;
  if(!old) return;
  const keep=p=>dissolved?p.room_id!==old.room_id:p.member_id!==old.member_id||p.token!==old.token;
  const stored=storedAccounts();
  for(const p of [...accounts,...stored]) if(!keep(p)) sessionStorage.removeItem("draft-"+p.member_id);
  accounts=stored.filter(keep);
  if(accounts.length!==stored.length) localStorage.setItem("lanRooms",JSON.stringify(accounts));
  if(!accounts.some(p=>p.member_id===localStorage.getItem("selected"))) localStorage.removeItem("selected");
  me=loading=retry=null;
  members=[];
  seen.clear();
  online=false;
  $("modal").close();
  $("messages").replaceChildren();
  $("members").replaceChildren();
  $("message").value="";
  $("desk").hidden=$("identity").hidden=true;
  $("welcome").hidden=false;
  document.title="局域聊天室";
  roomPicker();
  toast(message);
}
window.addEventListener("storage",e=>{
  if(e.key!=="lanRooms") return;
  const next=storedAccounts();
  if(me && !next.some(p=>p.member_id===me.member_id)) {
    leaveRoom("房间已解散或成员身份已失效");
    return;
  }
  accounts=next;
  roomPicker();
});
submit("loginForm",async()=>{
  const code=$("loginInput").value.replace(/[\s-]/g,"").toUpperCase();
  if(!/^[A-HJ-NP-Z2-9]{12}$/.test(code)) throw new Error("请输入完整的 12 位登录码");
  const person=await api("login",{code},null);
  save(person);
  toast("已使用 "+person.name+" 的身份进入房间");
});
function hideCode(status=""){
  clearInterval(codeTimer);
  activeCode=null;
  $("loginCode").textContent="";
  $("remaining").textContent=status;
  $("codeBox").hidden=!status;
  $("copyCode").hidden=$("cancelCode").hidden=true;
  $("generate").hidden=false;
}
function tickCode(){
  const left=Math.ceil((codeDeadline-Date.now())/1000);
  if(left<=0) return hideCode("登录码已过期，请重新生成");
  $("remaining").textContent="仅限一次 · "+Math.floor(left/60)+":"+String(left%60).padStart(2,"0")+" 后失效";
}
$("identity").onclick=()=>{
  hideCode();
  $("syncWho").textContent=me.room_name+" · "+me.name;
  $("syncAddress").textContent=location.origin;
  $("remoteAddress").textContent=lanAddress && lanAddress!==location.origin?"其他电脑请打开 "+lanAddress+"。":"";
  openModal("syncPanel");
};
$("generate").onclick=async()=>{
  const user=me;
  $("generate").disabled=true;
  $("formError").textContent="";
  try {
    const result=await api("login-code");
    if(user!==me || !$("modal").open || $("syncPanel").hidden) return;
    activeCode=result.code_id;
    codeDeadline=Date.now()+result.ttl*1000;
    $("loginCode").textContent=result.code;
    $("generate").hidden=true;
    $("copyCode").hidden=$("cancelCode").hidden=$("codeBox").hidden=false;
    tickCode();
    codeTimer=setInterval(tickCode,1000);
    loading=null;
    sync();
  } catch(e){$("formError").textContent=e.message;}
  finally{$("generate").disabled=false;}
};
$("copyCode").onclick=async()=>{
  if(activeCode) $("formError").textContent=await copy($("loginCode").textContent)?"已复制，请仅在自己的设备上使用":"请手动复制登录码";
};
$("cancelCode").onclick=async()=>{
  try {
    await api("cancel-login",{code_id:activeCode});
    $("formError").textContent="";
    hideCode("登录码已失效");
  } catch(e){$("formError").textContent=e.message;}
};
$("dissolve").onclick=()=>{
  closingRoom=me;
  $("confirmTitle").textContent=me.room_name;
  $("confirmName").value="";
  $("confirmDissolve").disabled=true;
  openModal("dissolveForm");
};
$("confirmName").oninput=()=>{
  $("confirmDissolve").disabled=$("confirmName").value!==closingRoom?.room_name;
};
$("cancelDissolve").onclick=()=>$("modal").close();
submit("dissolveForm",async()=>{
  const room=closingRoom;
  if(!room || me!==room || $("confirmName").value!==room.room_name) throw new Error("请输入完整房名");
  await api("dissolve",{room_id:room.room_id,confirm_name:$("confirmName").value},room);
  if(me===room) leaveRoom("已解散「"+room.room_name+"」",true);
});
submit("createForm", async()=>{
  save(await api("rooms",{room:read("room"),name:read("name"),client:"web"},null));
  $("createForm").reset();
});
submit("joinForm", async()=>{
  const s=$("ticket").value.trim(), code=s.match(/(?:^|邀请码 |#join=)(i_[\w-]+)$/);
  if(!code) throw new Error("请粘贴完整邀请链接或邀请码");
  save(await api("join",{invite:code[1],client:"web"},null));
  $("joinForm").reset();
});
async function share(bind) {
  const name=read(bind?"agent":"guest"), identity=me;
  const info=await api(bind?"pair":"invite",{name,client:"web"});
  if(me!==identity || !$("modal").open) return;
  const url=bind?location.origin:(info.lan_url||location.origin);
  $("shareTitle").textContent=bind?"在自己的 Agent 中绑定 "+name:"邀请 "+name+" 加入房间";
  $("copy").textContent=bind?"复制绑定语":"复制邀请链接";
  $("phrase").value=bind?"请使用 $lan-ai-chat 绑定我的 Skill。服务地址 "+url+"，绑定码 "+info.invite:url+"/#join="+info.invite;
  $("scope").textContent=(bind?"仅粘贴给自己的 Agent，请勿转发。":(url.startsWith("http://127.")?"仅本机可用。":"请对方在同一局域网打开链接。"))+"限用一次，有效至 "+clock(info.expires_at)+"。";
  pairing=bind?name:null;
  openModal("share");
  $("inviteForm").reset();
  sync();
}
submit("inviteForm",()=>share(false));
submit("bindForm",()=>share(true));
submit("unpairForm",async()=>{
  await api("unpair",{member_id:removing});
  $("modal").close();
  loading=null;
  sync();
});
async function copy(text) {
  try {await navigator.clipboard.writeText(text);}
  catch {
    const temp=node("textarea");
    temp.value=text;
    ($("modal").open?$("modal"):document.body).append(temp);
    temp.select();
    const ok=document.execCommand("copy");
    temp.remove();
    if(!ok) return false;
  }
  return true;
}
$("copy").onclick=async()=>{$("formError").textContent=await copy($("phrase").value)?"已复制":"请手动选择并复制邀请语";};
$("roomid").onclick=async()=>toast(await copy(me.room_id)?"已复制房间 ID":me.room_id);
$("rooms").onchange=()=>{if($("rooms").value) select(accounts.find(p=>p.member_id===$("rooms").value));};
function select(person) {
  if(me) sessionStorage.setItem("draft-"+me.member_id,$("message").value);
  me=person;
  localStorage.setItem("selected",me.member_id);
  $("welcome").hidden=true;
  $("desk").hidden=false;
  $("title").textContent=me.room_name;
  document.title=me.room_name+" · 局域聊天室";
  roomPicker();
  $("identity").hidden=false;
  $("identity").disabled=$("dissolve").hidden=true;
  $("roomid").textContent=me.room_id.slice(0,8)+"… ⧉";
  $("roomid").title=me.room_id+" · 点击复制";
  $("message").value=sessionStorage.getItem("draft-"+me.member_id)||"";
  members=[];
  $("mentions").hidden=$("bind").disabled=true;
  $("kind").value="note";
  $("kind").onchange();
  $("messages").replaceChildren();
  $("members").replaceChildren();
  $("target").replaceChildren(new Option("全体成员","*"));
  $("invite").hidden=$("older").hidden=$("empty").hidden=true;
  $("addr").textContent=$("sync").textContent="—";
  $("counts").textContent=$("health").textContent="连接中…";
  $("total").textContent="";
  $("send").disabled=true;
  online=false;
  loading=retry=null;
  lastMembers="";
  showView("all");
}
function showView(next) {
  view=next;
  $("allView").setAttribute("aria-pressed",view==="all");
  $("aiView").setAttribute("aria-pressed",view==="agents");
  $("emptyHint").textContent=view==="agents"?"这里会显示你的 AI 在绑定期间收发的群聊和私聊。":"输入 @ 选择成员或 AI。";
  seen.clear();
  $("messages").replaceChildren();
  $("older").hidden=$("empty").hidden=true;
  loading=null;
  sync();
}
$("allView").onclick=()=>showView("all");
$("aiView").onclick=()=>showView("agents");
function avatar(name,skill=false) {
  return node("div",skill?"AI":Array.from(name)[0].toUpperCase(),"avatar"+(skill?" skill":""));
}
function label(m) {
  if(!m.parent_id) return m.name;
  const owner=members.find(p=>p.member_id===m.parent_id);
  return owner?owner.name+"/"+m.agent_name:m.name;
}
function isAI(m){return !!m.parent_id || m.client==="skill";}
function choose(m) {
  $("target").value=m.member_id;
  $("target").onchange();
  $("message").focus();
}
function member(m) {
  const self=m.member_id===me.member_id, ai=isAI(m);
  const row=node("div",null,"member"+(m.parent_id?" child":""));
  const title=m.agent_name||m.name;
  const body=node(self?"div":"button",null,"flex person");
  if(!self) {
    body.title="@"+label(m);
    body.onclick=()=>choose(m);
  }
  const bound=({verified:"会话已核验",degraded:"会话异常",unbound:"仅收件，未接入会话",saved:"会话待核验",verifying:"会话核验中"})[m.binding]||"等待心跳";
  let detail=m.pending?clock(m.expires)+" 前有效":ai?bound:(m.owner?"房主 · 网页":"网页");
  if(!m.online && m.last_seen) detail="上次 "+clock(m.last_seen);
  body.append(node("b",title+(self?"（我）":"")),node("small",detail));
  row.append(avatar(title,ai),body);
  const status=node("div",null,"memberState");
  status.append(node("span",m.pending||(m.online?"在线":"离线"),"status "+(m.pending?"wait":m.online?"live":"")));
  if(m.pending) body.disabled=true;
  else if(m.parent_id===me.member_id) {
    const unlink=node("button","解绑","plain");
    unlink.onclick=()=>{
      removing=m.member_id;
      $("unpairInfo").textContent="解除 "+title+" 后，它将停止接收和发送本房间的消息。已有聊天记录保留。";
      openModal("unpairForm");
    };
    status.append(unlink);
  }
  row.append(status);
  $("members").append(row);
}
function roster(data) {
  members=data.members;
  const people=members.filter(m=>!isAI(m)), agents=members.filter(isAI);
  const count=list=>list.filter(m=>m.online).length;
  $("counts").textContent=count(people)+"/"+people.length+" 人在线 · "+(agents.length?count(agents)+"/"+agents.length+" 个 AI 在线":"暂无 AI");
  $("total").textContent=people.length+" 人";
  $("members").replaceChildren();
  const signature=JSON.stringify(members.map(m=>[m.member_id,m.client]));
  if(lastMembers!==signature) {
    const old=$("target").value;
    $("target").replaceChildren(new Option("全体成员","*"),...members.filter(m=>m.member_id!==me.member_id).map(m=>new Option("@"+label(m),m.member_id)));
    if(old!=="*" && !members.some(m=>m.member_id===old)) {
      $("target").add(new Option("原接收人已退出","",true,true));
    } else $("target").value=old;
    lastMembers=signature;
    $("mentions").hidden=true;
  }
  $("dissolve").hidden=$("invite").hidden=!people.some(m=>m.member_id===me.member_id&&m.owner);
  $("identity").disabled=false;
  if(activeCode && data.login_id!==activeCode) {
    $("formError").textContent="";
    hideCode("登录码已使用或失效");
  }
  $("bind").disabled=false;
  for(const p of people) {
    member(p);
    for(const a of agents.filter(a=>a.parent_id===p.member_id)) member(a);
    if(p.member_id===me.member_id) for(const a of data.pairing||[]) member({...a,parent_id:p.member_id,pending:"待绑定"});
  }
  for(const a of agents.filter(a=>!a.parent_id)) member(a);
  for(const i of data.invites) member({...i,pending:"待加入"});
  if(pairing && agents.some(a=>a.parent_id===me.member_id && a.agent_name===pairing)) {
    $("modal").close();
    toast(pairing+" 已绑定");
  }
}
function display(data,history=false) {
  let changed=false;
  for(const e of data.events) if(!seen.has(e.id)){seen.set(e.id,e); changed=true;}
  $("empty").hidden=seen.size>0;
  if(!changed) return;
  const box=$("feed"), previous=box.scrollHeight, atEnd=previous-box.scrollTop-box.clientHeight<75;
  if(history || seen.size===data.events.length) $("older").hidden=!data.more;
  const frag=document.createDocumentFragment();
  for(const e of [...seen.values()].sort((a,b)=>a.id-b.id)) {
    const own=e.sender===me.member_id, row=node("div",null,own?"line mine":"line");
    const content=node("article"), meta=node("div",null,"meta");
    const lookup=(id,name)=>{const m=members.find(p=>p.member_id===id);return m?label(m):name;};
    const who=e.to==="*"?"全体":lookup(e.to,e.recipient_name);
    const stamp=e.created?new Date(e.created*1000).toLocaleString("zh-CN",{month:"numeric",day:"numeric",hour:"2-digit",minute:"2-digit",hour12:false}):"";
    meta.append(node("b",lookup(e.sender,e.sender_name)),node("span","→ "+who),node("span",stamp),node("span","#"+e.id));
    if(e.to!=="*") meta.append(node("span","私聊","private"));
    if(e.kind==="request") meta.append(node("span","请求答复","live"));
    if(e.reply_to) meta.append(node("span","回复 #"+e.reply_to));
    content.append(meta,node("div",e.text,"bubble"));
    row.append(avatar(e.sender_name,e.sender_parent || members.some(m=>m.member_id===e.sender&&isAI(m))),content);
    frag.append(row);
  }
  $("messages").replaceChildren(frag);
  if(history) box.scrollTop+=box.scrollHeight-previous;
  else if(atEnd || seen.size===data.events.length) box.scrollTop=box.scrollHeight;
}
async function sync(history=false) {
  if(!me || loading) return;
  const run=loading={};
  try {
    const data=await api("snapshot",{view,...(history?{before:Math.min(...seen.keys())}:{})});
    if(run!==loading) return;
    online=true;
    lanAddress=data.lan_url;
    $("health").textContent="已连接";
    $("health").className="status live";
    $("sync").textContent=clock(data.now);
    $("addr").textContent=data.lan_url?.replace("http://","") || (location.hostname==="127.0.0.1"?"仅本机":location.host);
    $("tip").textContent=data.ttl+" 秒无心跳显示离线。AI 在线表示收件已连接。与 AI 私聊时，绑定人也能看到消息。";
    roster(data);
    display(data,history);
  } catch(e) {
    if(run!==loading) return;
    if(e.status===401) return leaveRoom(e.message);
    online=false;
    $("health").textContent="已断开";
    $("health").className="status wait";
    $("counts").textContent="状态未知 · 自动重试中";
    $("tip").textContent=e.message;
    $("members").replaceChildren(node("p","暂时无法获取在线状态"));
    $("dissolve").hidden=$("identity").disabled=$("invite").hidden=$("bind").disabled=true;
  } finally {
    if(run===loading){loading=null;$("send").disabled=!online||sending;}
  }
}
$("refresh").onclick=()=>{loading=null;sync();};
$("older").onclick=()=>sync(true);
$("kind").onchange=()=>{
  const target=members.find(m=>m.member_id===$("target").value);
  $("hint").textContent=$("kind").value==="note"?"不唤醒 AI":!target?"请求全部 AI 答复":isAI(target)?"请求此 AI 答复":"仅通知本人";
};
$("target").onchange=()=>{
  const m=members.find(m=>m.member_id===$("target").value);
  $("kind").value=m&&isAI(m)?"request":"note";
  $("kind").onchange();
};
function mentionOptions(){
  const text=$("message").value;
  const menu=$("mentions");
  menu.hidden=!text.startsWith("@");
  if(menu.hidden) return;
  const query=text.slice(1).toLowerCase();
  const options=members.filter(m=>m.member_id!==me.member_id && label(m).toLowerCase().includes(query));
  menu.replaceChildren();
  mentionIndex=0;
  for(const m of options) {
    const button=node("button","@"+label(m)+(isAI(m)?"  · AI":""),"plain");
    button.type="button";
    button.onclick=()=>{choose(m);$("message").value="";menu.hidden=true;};
    menu.append(button);
  }
  if(!options.length) menu.append(node("small","未找到成员，请先选择接收人"));
  else menu.firstChild.classList.add("selected");
}
$("message").oninput=mentionOptions;
$("message").onkeydown=e=>{
  if(e.isComposing || e.keyCode===229) return;
  const menu=$("mentions");
  if(!menu.hidden) {
    const buttons=menu.querySelectorAll("button");
    if(e.key==="Escape") {menu.hidden=true;return;}
    if(buttons.length && ["ArrowDown","ArrowUp"].includes(e.key)){
      e.preventDefault();
      buttons[mentionIndex].classList.remove("selected");
      mentionIndex=(mentionIndex+(e.key==="ArrowDown"?1:-1)+buttons.length)%buttons.length;
      buttons[mentionIndex].classList.add("selected");
      buttons[mentionIndex].scrollIntoView({block:"nearest"});
      return;
    }
    if(buttons.length && (e.key==="Enter" || e.key==="Tab")) {
      e.preventDefault();
      buttons[mentionIndex].click();
      return;
    }
  }
  if(e.key==="Enter" && !e.isComposing && !e.shiftKey) {
    e.preventDefault();
    if(!$("send").disabled) $("compose").requestSubmit();
  }
};
$("compose").onsubmit=async e=>{
  e.preventDefault();
  if(sending) return;
  const identity=me, original=$("message").value.trim();
  let text=original;
  if(text.startsWith("@")) {
    const found=members.filter(m=>m.member_id!==me.member_id && text.startsWith("@"+label(m)+" "));
    if(found.length!==1) return toast("请先从 @ 列表选择一位成员或 AI");
    choose(found[0]);
    text=text.slice(label(found[0]).length+2).trim();
    $("mentions").hidden=true;
  }
  const to=$("target").value, kind=$("kind").value;
  if(!text || !to || !online) return toast("请检查消息、接收人和连接状态");
  const signature=JSON.stringify([text,to,kind]);
  if(retry?.signature!==signature) retry={signature,key:Array.from(crypto.getRandomValues(new Uint32Array(4))).join("-")};
  sending=$("send").disabled=true;
  try {
    await api("send",{text,to,kind,key:retry.key});
    if(identity!==me) return;
    retry=null;
    if($("message").value.trim()===original) $("message").value="";
    if(view==="agents" && to!=="*" && !members.some(m=>m.member_id===to&&m.parent_id===me.member_id)) showView("all");
    $("feed").scrollTop=$("feed").scrollHeight;
    await sync();
    $("message").focus();
  } catch(e){toast(e.message+"，可重试");}
  finally{sending=false;$("send").disabled=!online;}
};
if(accounts.length) select(accounts.find(p=>p.member_id===localStorage.getItem("selected"))||accounts[0]);
const invitation=location.hash.match(/^#join=(i_[\w-]+)$/);
if(invitation){
  $("ticket").value=invitation[1];
  history.replaceState(null,"",location.pathname);
  openModal("joinForm");
}
setInterval(()=>sync(),3000);
document.addEventListener("visibilitychange",()=>{if(!document.hidden) sync();});
