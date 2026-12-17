/* 明辨前端 · admin.js —— 管理后台（管理员令牌 / 用户管理 / 反馈 / 知识库 / 子智能体 / 运营看板入口）
   app.js 拆分模块 12/15（经典脚本，按 index_v2.html 中的脚本标签顺序加载，共享全局作用域）。
   无构建步骤：改完直接用 `node --check src/web/js/*.js src/web/app.js` 做语法校验。 */

/* ---------- 管理后台（管理员可见） ---------- */
const ADM_TOK = 'mj_admin_token';   // 只存 sessionStorage：关闭标签页即清
let meRole = '';
function admTok(){ return sessionStorage.getItem(ADM_TOK) || ''; }
async function adminFetch(path, opt={}){
  opt.headers = Object.assign({'X-Admin-Token': admTok(), 'Content-Type':'application/json'}, opt.headers||{});
  return fetch(BASE + path, opt);
}
function copyText(text, btn){
  const done = ok=>{ if(!btn) return; const old=btn.textContent; btn.textContent= ok?'已复制':'复制失败';
    setTimeout(()=>{ btn.textContent=old; }, 1200); };
  try{
    if(navigator.clipboard && navigator.clipboard.writeText){
      navigator.clipboard.writeText(text).then(()=>done(true), ()=>done(false));
    }else{
      const ta=document.createElement('textarea'); ta.value=text; document.body.appendChild(ta);
      ta.select(); const ok=document.execCommand('copy'); ta.remove(); done(ok);
    }
  }catch(e){ done(false); }
}
function showSecretKey(title, keyVal, hint){
  const box = $('admNewKey'); if(!box) return;
  box.innerHTML = '<div class="keybox"><b>'+esc(title)+'</b><br>'
    + '<code>'+esc(keyVal)+'</code> '
    + '<button class="admbtn" id="admCopyKey" type="button">复制</button><br>'
    + '<span class="admmuted">'+esc(hint || '请立即保存，服务端只存哈希。')+'</span></div>';
  const cp = $('admCopyKey');
  if(cp) cp.onclick = ()=>copyText(keyVal, cp);
}
async function admLoadFeedback(){
  const box = $('admFeedback'); if(!box) return;
  if(!admTok()){ box.innerHTML = '<p class="admmuted">请先输入管理员令牌。</p>'; return; }
  box.innerHTML = '<p class="admmuted">加载中…</p>';
  const rating = $('admFbFilter') ? $('admFbFilter').value : '';
  let url = '/v1/feedback?limit=100';
  if(rating === '1' || rating === '-1') url += '&rating=' + rating;
  let r;
  try{ r = await adminFetch(url); }
  catch(e){ box.innerHTML = '<p class="admmuted">网络错误：'+esc(String(e))+'</p>'; return; }
  if(!r.ok){
    let msg = 'HTTP '+r.status; try{ msg = (await r.json()).detail || msg; }catch(e){}
    box.innerHTML = '<p class="admmuted">加载失败：'+esc(msg)+'</p>';
    $('admFbSummary').textContent = '';
    return;
  }
  const d = await r.json(); const rows = d.feedback || [];
  $('admFbSummary').textContent = '（共 ' + rows.length + ' 条）';
  if(!rows.length){ box.innerHTML = '<p class="admmuted">暂无反馈记录。</p>'; return; }
  box.innerHTML = '<table class="admtable"><thead><tr>'
    + '<th>时间</th><th>评价</th><th>消息 ID</th><th>会话</th><th>标签</th><th>备注</th>'
    + '</tr></thead><tbody>'
    + rows.map(f=>'<tr>'
      + '<td>'+esc(fmtTime(f.created_at))+'</td>'
      + '<td>'+(Number(f.rating) > 0 ? '👍 有用' : '👎 没用')+'</td>'
      + '<td><code>'+esc(String(f.message_id == null ? '-' : f.message_id))+'</code></td>'
      + '<td><code>'+esc(String(f.session_id || '-'))+'</code></td>'
      + '<td>'+esc(f.reason_tag || '-')+'</td>'
      + '<td class="wrap">'+esc(f.comment || '-')+'</td>'
      + '</tr>').join('')
    + '</tbody></table>';
}
async function admLoadUsers(){
  const box = $('admUsers'); if(!box) return;
  if(!admTok()){ box.innerHTML = '<p class="admmuted">请先输入管理员令牌。</p>'; return; }
  $('admMsg').textContent = '';
  box.innerHTML = '<p class="admmuted">加载中…</p>';
  let r;
  try{ r = await adminFetch('/v1/users'); }
  catch(e){ box.innerHTML = '<p class="admmuted">网络错误：'+esc(String(e))+'</p>'; return; }
  if(!r.ok){
    let msg = 'HTTP '+r.status; try{ msg = (await r.json()).detail || msg; }catch(e){}
    $('admMsg').innerHTML = '<span style="color:var(--warn)">加载失败：'+esc(msg)+'</span>';
    box.innerHTML = '<p class="admmuted">请检查管理员令牌。</p>';
    return;
  }
  const d = await r.json(); const rows = d.users || [];
  admUsersCache = rows;
  $('admUserCount').textContent = '（' + rows.length + ' 个）';
  if(!rows.length){ box.innerHTML = '<p class="admmuted">暂无用户。</p>'; return; }
  box.innerHTML = '<table class="admtable"><thead><tr>'
    + '<th>姓名</th><th>用户 ID</th><th>角色</th><th>部门 / 密级</th><th>状态</th><th>Key 前缀</th><th>操作</th>'
    + '</tr></thead><tbody>'
    + rows.map(u=>'<tr>'
      + '<td title="创建于 '+esc(fmtTime(u.created_at))+'">'+esc(u.name || '-')+'</td>'
      + '<td><code>'+esc(u.id || '')+'</code></td>'
      + '<td>'+esc(tierRoleLabel(u.role))+'</td>'
      + '<td>'+esc(u.dept_id || '-')+' <span class="admmuted">/ ' + esc(String(u.secret_clearance == null ? '-' : u.secret_clearance)) + '</span></td>'
      + '<td>'+(u.status === 'active' ? '<span class="st ok">启用</span>' : '<span class="st no">停用</span>')+'</td>'
      + '<td><code>'+esc((u.api_key_prefix || '') + '…')+'</code></td>'
      + '<td style="white-space:nowrap"><button class="admbtn" data-edit="'+esc(u.id || '')+'" type="button">编辑</button> '
      + '<button class="admbtn" data-toggle="'+esc(u.id || '')+'" data-status="'+esc(u.status || 'active')+'" data-name="'+esc(u.name || u.id || '')+'" type="button">'
      + (u.status === 'active' ? '停用' : '启用') + '</button> '
      + '<button class="admbtn" data-rotate="'+esc(u.id || '')+'" data-name="'+esc(u.name || u.id || '')+'" type="button">轮换 Key</button></td>'
      + '</tr>').join('')
    + '</tbody></table>';
  box.querySelectorAll('button[data-edit]').forEach(btn=>{
    btn.onclick = ()=>admEditUser(btn.dataset.edit);
  });
  box.querySelectorAll('button[data-toggle]').forEach(btn=>{
    btn.onclick = ()=>admToggleUser(btn.dataset.toggle, btn.dataset.status, btn.dataset.name);
  });
  box.querySelectorAll('button[data-rotate]').forEach(btn=>{
    btn.onclick = async ()=>{
      if(!confirm('确认轮换「' + btn.dataset.name + '」的 API Key？旧 Key 宽限期后失效。')) return;
      btn.disabled = true;
      try{
        const rr = await adminFetch('/v1/users/rotate-key', {
          method:'POST', body: JSON.stringify({user_id: btn.dataset.rotate})});
        if(rr.ok){
          const rd = await rr.json();
          showSecretKey('新 API Key（' + btn.dataset.name + '）', rd.api_key,
                        '旧 Key 进入宽限期后失效；请立即保存新 Key（只显示这一次）。');
          admLoadUsers();
        }else{
          btn.disabled = false;
          let msg = 'HTTP '+rr.status; try{ msg = (await rr.json()).detail || msg; }catch(e){}
          $('admMsg').innerHTML = '<span style="color:var(--warn)">轮换失败：'+esc(msg)+'</span>';
        }
      }catch(e){
        btn.disabled = false;
        $('admMsg').innerHTML = '<span style="color:var(--warn)">轮换失败：'+esc(String(e))+'</span>';
      }
    };
  });
}
let admUsersCache = [];
let admEditId = '';
function admEditUser(uid){
  const u = admUsersCache.find(x=>x.id === uid);
  const box = $('admUserEdit'); if(!u || !box) return;
  admEditId = uid;
  $('admEditWho').textContent = '编辑用户：' + (u.name || u.id) + '（' + u.id + '）';
  $('admEditName').value = u.name || '';
  $('admEditRole').value = u.role || 'employee';
  $('admEditDept').value = u.dept_id || '';
  $('admEditClear').value = String(u.secret_clearance == null ? 1 : u.secret_clearance);
  $('admEditStatus').value = u.status || 'active';
  if($('admEditQMsg')) $('admEditQMsg').value = (u.quota_messages_per_day == null ? '' : String(u.quota_messages_per_day));
  if($('admEditQSearch')) $('admEditQSearch').value = (u.quota_searches_per_day == null ? '' : String(u.quota_searches_per_day));
  box.style.display = '';
  $('admEditName').focus();
}
function admCancelEdit(){
  admEditId = '';
  const box = $('admUserEdit'); if(box) box.style.display = 'none';
}
async function admPatchUser(uid, payload){
  const r = await adminFetch('/v1/users/' + encodeURIComponent(uid), {
    method:'PATCH', body: JSON.stringify(payload)});
  if(!r.ok){
    let msg = 'HTTP ' + r.status; try{ msg = (await r.json()).detail || msg; }catch(e){}
    throw new Error(msg);
  }
  return r.json();
}
async function admSaveUser(){
  if(!admEditId) return;
  const payload = {
    name: ($('admEditName').value || '').trim(),
    role: $('admEditRole').value,
    dept_id: ($('admEditDept').value || '').trim(),
    secret_clearance: parseInt($('admEditClear').value, 10),
    status: $('admEditStatus').value,
  };
  const qField = id => { const el = $(id); if(!el) return null; const v = (el.value || '').trim(); return v === '' ? null : Number(v); };
  payload.quota_messages_per_day = qField('admEditQMsg');
  payload.quota_searches_per_day = qField('admEditQSearch');
  for(const k of ['quota_messages_per_day', 'quota_searches_per_day']){
    const v = payload[k];
    if(v !== null && (!Number.isInteger(v) || v < 0)){
      $('admMsg').textContent = '每日配额必须是非负整数（0=不限制，留空=继承平台默认）';
      return;
    }
  }
  if(!payload.name){ $('admEditName').focus(); $('admMsg').textContent = '姓名不能为空'; return; }
  const btn = $('admSave'); btn.disabled = true;
  try{
    const d = await admPatchUser(admEditId, payload);
    const n = Object.keys(d.changed || {}).length;
    const savedId = admEditId;
    admCancelEdit();
    await admLoadUsers();   // 注意顺序：admLoadUsers 开头会清空 admMsg，成功提示必须放它后面
    $('admMsg').innerHTML = '<span style="color:var(--ok, #1f8f4e)">已更新用户 ' + esc(savedId)
      + (n ? '（' + esc(Object.keys(d.changed).join(' / ')) + '）' : '（无变化）') + '</span>';
  }catch(e){
    $('admMsg').innerHTML = '<span style="color:var(--warn)">保存失败：' + esc(String(e.message || e)) + '</span>';
  }finally{ btn.disabled = false; }
}
async function admToggleUser(uid, curStatus, name){
  const next = curStatus === 'active' ? 'disabled' : 'active';
  if(next === 'disabled' && !confirm('确认停用「' + name + '」？停用后该用户所有 API Key 立刻失效。')) return;
  try{
    await admPatchUser(uid, {status: next});
    await admLoadUsers();
    $('admMsg').innerHTML = '<span style="color:var(--ok, #1f8f4e)">已' + (next === 'active' ? '启用' : '停用')
      + '用户 ' + esc(name) + '</span>';
  }catch(e){
    $('admMsg').innerHTML = '<span style="color:var(--warn)">操作失败：' + esc(String(e.message || e)) + '</span>';
  }
}
async function admCreateUser(){
  const name = ($('admName').value || '').trim();
  const role = $('admRole').value || 'employee';
  if(!name){ $('admName').focus(); $('admMsg').textContent = '请填写姓名/备注'; return; }
  if(!admTok()){ $('admMsg').textContent = '请先输入管理员令牌'; return; }
  const btn = $('admCreate'); btn.disabled = true;
  try{
    const r = await adminFetch('/v1/users', {method:'POST', body: JSON.stringify({name, role})});
    if(!r.ok){
      let msg = 'HTTP '+r.status; try{ msg = (await r.json()).detail || msg; }catch(e){}
      $('admMsg').innerHTML = '<span style="color:var(--warn)">创建失败：'+esc(msg)+'</span>';
      return;
    }
    const d = await r.json();
    $('admName').value = '';
    showSecretKey('新用户「' + name + '」的 API Key', d.api_key,
                  '只显示这一次，请立即交给用户保存；库中只有哈希。');
    admLoadUsers();
  }catch(e){
    $('admMsg').innerHTML = '<span style="color:var(--warn)">创建失败：'+esc(String(e))+'</span>';
  }finally{ btn.disabled = false; }
}
function renderAdminModels(){
  const box = $('admModels'); if(!box) return;
  if(!MODELS.length){ box.innerHTML = '<p class="admmuted">模型目录为空（/v1/models 未返回）。</p>'; return; }
  const readyCount = MODELS.filter(m=>m.ready).length;
  $('admModelSummary').textContent = '（' + readyCount + ' / ' + MODELS.length + ' 个可用）';
  box.innerHTML = '<table class="admtable"><thead><tr>'
    + '<th>模型</th><th>ID</th><th>供应商</th><th>标签</th><th>状态</th></tr></thead><tbody>'
    + MODELS.map(m=>'<tr>'
      + '<td>'+esc(m.label || m.id) + (m.default ? ' <span class="admmuted">默认</span>' : '')+'</td>'
      + '<td><code>'+esc(m.id || '')+'</code></td>'
      + '<td>'+esc(m.provider || '-')+'</td>'
      + '<td>'+esc((m.tags || []).join(' / ') || '-')+'</td>'
      + '<td>'+(m.ready ? '<span class="st ok">Key 已配置</span>' : '<span class="st no">Key 未配置</span>')+'</td>'
      + '</tr>').join('')
    + '</tbody></table>';
}
async function renderAdminKb(){
  const box = $('admKb'); if(!box) return;
  box.innerHTML = '<p class="admmuted">正在探活…</p>';
  try{
    const r = await api('/v1/kb/status');
    if(!r.ok) throw new Error('HTTP '+r.status);
    const d = await r.json();
    const fmt = v => (v===null || v===undefined || v==='') ? '-' : v;
    const ch = d.channels || {}; const mcp = ch.mcp || {}, http = ch.http || {};
    $('admKbSummary').textContent = d.connected ? '（已接入 · 文档 ' + fmt(d.doc_count) + ' 条）' : '（未就绪）';
    box.innerHTML = '<div class="admwrap"><table class="admtable"><tbody>'
      + '<tr><th>连接</th><td>'+(d.connected ? '<span class="st ok">已接入</span>' : '<span class="st no">未就绪</span>')+'</td></tr>'
      + '<tr><th>文档条数</th><td>'+esc(String(fmt(d.doc_count)))+'</td></tr>'
      + '<tr><th>检索后端</th><td>'+esc(String(fmt(d.backend)))+'</td></tr>'
      + '<tr><th>索引</th><td>'+esc(String(fmt(d.index)))+'</td></tr>'
      + '<tr><th>向量维度</th><td>'+esc(String(fmt(d.embedding_dim)))+'</td></tr>'
      + '<tr><th>重排 / 路由</th><td>'+(d.reranker?'开':'关')+' / '+(d.route?'开':'关')+'</td></tr>'
      + '<tr><th>MCP 通道</th><td>'+(mcp.ok ? '✅ '+esc((mcp.tools||[]).join(' / ')) : '—')+'</td></tr>'
      + '<tr><th>HTTP 通道</th><td>'+(http.ok ? '✅' : '—')+'</td></tr>'
      + (d.error ? '<tr><th>错误</th><td class="wrap">'+esc(String(d.error))+'</td></tr>' : '')
      + '</tbody></table></div>';
  }catch(e){
    $('admKbSummary').textContent = '（探活失败）';
    box.innerHTML = '<p class="admmuted">探活失败：'+esc(String(e))+'</p>';
  }
}
