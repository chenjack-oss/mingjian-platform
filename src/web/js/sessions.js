/* 明辨前端 · sessions.js —— 会话列表与切换（refreshList / openSession / newSessionUI / 输入框定位）
   app.js 拆分模块 2/15（经典脚本，按 index_v2.html 中的脚本标签顺序加载，共享全局作用域）。
   无构建步骤：改完直接用 `node --check src/web/js/*.js src/web/app.js` 做语法校验。 */

/* ---------- 会话 ---------- */
function fmtTime(t){
  if(!t) return '';
  // 后端 SQLite 返回的是无时区的 UTC 字符串（如 2026-12-15T19:08:00），
  // 直接 new Date() 会被当成当地时间（差 8 小时）；没有时区标记时按 UTC 解析。
  let iso = String(t);
  if(!/[zZ]|[+-]\d\d:?\d\d$/.test(iso)) iso = iso.replace(' ', 'T') + 'Z';
  const d = new Date(iso);
  if(isNaN(d.getTime())) return '';
  const now = new Date();
  const sameDay = d.toDateString() === now.toDateString();
  const pad = n => String(n).padStart(2,'0');
  return sameDay ? (pad(d.getHours())+':'+pad(d.getMinutes()))
                 : (d.getMonth()+1)+'/'+d.getDate()+' '+pad(d.getHours())+':'+pad(d.getMinutes());
}
async function refreshList(){
  const r = await api('/v1/sessions');
  if(!r.ok) return;
  const list = await r.json();
  const box = $('list'); box.innerHTML='';
  const q = ($('histSearch') ? $('histSearch').value : '').trim().toLowerCase();
  let ss = list.sessions||[];
  if(q) ss = ss.filter(s => (s.title || '新对话').toLowerCase().includes(q));
  if(!ss.length){
    box.innerHTML = '<div class="empty">' + (q ? '没有匹配的会话' : '暂无对话历史') + '</div>';
    return;
  }
  ss.forEach(s=>{
    const d = document.createElement('div');
    d.className = 'hitem' + (s.id===sid?' on':'');
    const title = document.createElement('div'); title.className='htitle';
    title.textContent = s.title || '新对话';
    const tm = document.createElement('div'); tm.className='htime';
    tm.textContent = fmtTime(s.updated_at || s.created_at);
    const acts = document.createElement('div'); acts.className='hacts';
    const ren = document.createElement('button'); ren.className='hact'; ren.type='button';
    ren.textContent='✎'; ren.title='重命名';
    ren.onclick = async (e)=>{
      e.stopPropagation();
      const nt = prompt('重命名会话', s.title || '新对话');
      if(nt === null) return;
      const v = nt.trim(); if(!v) return;
      const rr = await api('/v1/sessions/'+s.id, {method:'PATCH', body: JSON.stringify({title:v})});
      if(rr.ok){ if(s.id===sid) $('title').textContent=v; refreshList(); }
      else {
        let msg = '重命名失败';
        try{ const d = await rr.json(); if(d.detail) msg += '：' + d.detail; }catch(e){}
        alert(msg);
      }
    };
    const del = document.createElement('button'); del.className='hact'; del.type='button';
    del.textContent='×'; del.title='删除会话';
    del.onclick = async (e)=>{
      e.stopPropagation();
      if(!confirm('删除会话「' + (s.title || '新对话') + '」？消息将一并删除。')) return;
      const rr = await api('/v1/sessions/'+s.id, {method:'DELETE'});
      if(rr.ok){
        if(s.id === sid){ newSessionUI(); }
        else refreshList();
      }
    };
    acts.appendChild(ren); acts.appendChild(del);
    d.appendChild(title); d.appendChild(tm); d.appendChild(acts);
    d.onclick = ()=>openSession(s.id, s.title);
    box.appendChild(d);
  });
}

function newSessionUI(){
  // 不立刻建后端会话：首条消息发出时才建（lazy），空态才能显示 hero
  sid = null;
  $('title').textContent = '新对话';
  $('log').innerHTML=''; $('log').hidden = true;
  $('chatTop').hidden = true;
  $('hero').hidden = false;
  $('heroBottom').hidden = true;
  $('tierBadge').textContent=''; $('srcBadge').hidden = true;
  if($('fileBar')) $('fileBar').innerHTML='';
  if($('artifactBar')) $('artifactBar').innerHTML='';
  refreshList();
}

async function openSession(id, title){
  sid = id;
  enterChatView();
  $('title').textContent = title || '新对话';
  const r = await api('/v1/sessions/'+id);
  if(!r.ok) return;
  const d = await r.json();
  $('log').innerHTML='';
  (d.messages||[]).forEach(m=>paint(m.role, m.content, m.tier, m.meta, m.id));
  $('log').scrollTop = $('log').scrollHeight;
  loadSessionFiles(id);
  if(typeof loadSessionArtifacts === 'function') loadSessionArtifacts(id);
  refreshList();
}

function showChat(){ showView('chat'); }
function enterChatView(){
  showChat();
  $('hero').hidden = true;
  $('chatTop').hidden = false;
  $('log').hidden = false;
  $('heroBottom').hidden = false;
}
function activeInput(){
  return $('hero').hidden ? $('input2') : $('input');
}
