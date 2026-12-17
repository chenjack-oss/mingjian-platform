/* 明辨前端 · apps.js —— 应用管理（接入方应用与 Key / 用量成本 / 预算快照）
   app.js 拆分模块 14/15（经典脚本，按 index_v2.html 中的脚本标签顺序加载，共享全局作用域）。
   无构建步骤：改完直接用 `node --check src/web/js/*.js src/web/app.js` 做语法校验。 */

/* ---------- 应用管理（接入方，D3-4） ---------- */
let admAppKey = '';
let admAppCache = null;
function admAppFillOwners(){
  const sel = $('admAppOwner'); if(!sel) return;
  const users = (typeof admUsersCache !== 'undefined' && admUsersCache) ? admUsersCache : [];
  const old = sel.value;
  sel.innerHTML = users.length
    ? users.map(u=>'<option value="'+esc(u.id)+'">'+esc((u.name||u.id)+' · '+u.id)+'</option>').join('')
    : '<option value="">请先加载用户列表</option>';
  if(old && users.some(u=>u.id === old)) sel.value = old;
}
async function admLoadApps(){
  const box = $('admApps'); if(!box) return;
  if(!admTok()){ box.innerHTML = '<p class="admmuted">请先输入管理员令牌。</p>'; if($('admAppSummary')) $('admAppSummary').textContent=''; return; }
  admAppFillOwners();
  box.innerHTML = '<p class="admmuted">加载中…</p>';
  let r; try{ r = await adminFetch('/v1/apps'); }
  catch(e){ box.innerHTML = '<p class="admmuted">网络错误：'+esc(String(e))+'</p>'; return; }
  if(!r.ok){
    let msg = 'HTTP '+r.status; try{ msg = (await r.json()).detail || msg; }catch(e){}
    box.innerHTML = '<p class="admmuted">加载失败：'+esc(msg)+'</p>'; return;
  }
  const d = await r.json(); const rows = d.apps || [];
  if($('admAppSummary')) $('admAppSummary').textContent = '（' + rows.length + ' 个应用）';
  if(!rows.length){ box.innerHTML = '<p class="admmuted">还没有接入应用。填写上方表单创建一个（例如「财务系统」，owner 选一个用户）。</p>'; return; }
  box.innerHTML = '<table class="admtable"><thead><tr>'
    + '<th>应用</th><th>ID</th><th>Owner</th><th>组织</th><th>Scopes</th><th>状态</th><th>Keys</th><th>今日消息</th><th>操作</th>'
    + '</tr></thead><tbody>'
    + rows.map(a=>'<tr>'
      + '<td>'+esc(a.name||'-')+'</td>'
      + '<td><code>'+esc(a.id||'')+'</code></td>'
      + '<td><code>'+esc(a.owner_id||'')+'</code></td>'
      + '<td>'+esc(a.org_id || '-')+'</td>'
      + '<td>'+esc(a.scopes || '-')+'</td>'
      + '<td>'+(a.status === 'active' ? '<span class="st ok">启用</span>' : '<span class="st no">停用</span>')+'</td>'
      + '<td>'+esc(String(a.keys_count == null ? 0 : a.keys_count))+'</td>'
      + '<td>'+esc(String((a.today && a.today.messages) || 0))+'</td>'
      + '<td><button class="admbtn" data-app-open="'+esc(a.id||'')+'" type="button">查看</button></td>'
      + '</tr>').join('')
    + '</tbody></table>';
  box.querySelectorAll('button[data-app-open]').forEach(b=>{
    b.onclick = ()=>admOpenApp(b.dataset.appOpen);
  });
}
async function admOpenApp(id){
  admAppKey = id;
  const panel = $('admAppDetail'); if(panel) panel.style.display = '';
  if($('admAppDetailMsg')) $('admAppDetailMsg').textContent = '';
  if($('admAppNewKey')) $('admAppNewKey').innerHTML = '';
  await admLoadAppDetail();
}
function admCloseApp(){
  admAppKey = ''; admAppCache = null;
  const p = $('admAppDetail'); if(p) p.style.display = 'none';
}
async function admLoadAppDetail(){
  if(!admAppKey) return;
  let r; try{ r = await adminFetch('/v1/apps/' + encodeURIComponent(admAppKey)); }
  catch(e){ if($('admAppDetailMsg')) $('admAppDetailMsg').innerHTML = '<span style="color:var(--warn)">网络错误：'+esc(String(e))+'</span>'; return; }
  if(!r.ok){
    let msg = 'HTTP '+r.status; try{ msg = (await r.json()).detail || msg; }catch(e){}
    if($('admAppDetailMsg')) $('admAppDetailMsg').innerHTML = '<span style="color:var(--warn)">加载失败：'+esc(msg)+'</span>'; return;
  }
  const d = await r.json(); const a = d.app || {}; const keys = d.keys || [];
  const q = d.quota || {}; const cfg = q.configured || {}; const eff = q.effective || {}; const today = q.today || {};
  admAppCache = d;
  if($('admAppWho')) $('admAppWho').textContent = '应用：' + (a.name||'') + '（' + (a.id||'') + '）· owner ' + (a.owner_id||'-') + ' · 组织 ' + (a.org_id||'未绑定') + ' · 状态 ' + (a.status||'');
  if($('admAppScopesEdit')) $('admAppScopesEdit').value = a.scopes || '';
  if($('admAppQMsg')){ $('admAppQMsg').value = (cfg.messages_per_day == null ? '' : String(cfg.messages_per_day)); $('admAppQMsg').placeholder = '每日消息配额（留空=默认 '+((eff.messages&&eff.messages.default_limit)||'-')+'，0=不限）'; }
  if($('admAppQSearch')){ $('admAppQSearch').value = (cfg.searches_per_day == null ? '' : String(cfg.searches_per_day)); $('admAppQSearch').placeholder = '每日检索配额（留空=默认 '+((eff.searches&&eff.searches.default_limit)||'-')+'，0=不限）'; }
  if($('admAppToggle')) $('admAppToggle').textContent = (a.status === 'active') ? '停用' : '启用';
  if($('admAppBudgetCny')) $('admAppBudgetCny').value = (a.budget_cny == null ? '' : String(a.budget_cny));
  if($('admAppBudgetTokens')) $('admAppBudgetTokens').value = (a.budget_tokens == null ? '' : String(a.budget_tokens));
  if($('admAppBudgetAction')) $('admAppBudgetAction').value = a.budget_action || 'alert';
  // Key 列表
  const kb = $('admAppKeys'); if(kb){
    if(!keys.length){ kb.innerHTML = '<p class="admmuted">还没有 Key，点击「签发新 Key」生成第一把（明文只显示一次）。</p>'; }
    else{
      kb.innerHTML = '<table class="admtable"><thead><tr>'
        + '<th>Key ID</th><th>标签</th><th>前缀</th><th>状态</th><th>过期</th><th>最后使用</th><th>操作</th>'
        + '</tr></thead><tbody>'
        + keys.map(k=>'<tr>'
          + '<td><code>'+esc(k.id||'')+'</code></td>'
          + '<td>'+esc(k.label || '-')+'</td>'
          + '<td><code>'+esc(k.key_prefix||'')+'…</code></td>'
          + '<td>'+(k.status === 'active' ? '<span class="st ok">有效</span>' : '<span class="st no">已吊销</span>')+'</td>'
          + '<td>'+esc(k.expires_at ? fmtTime(k.expires_at) : '永久')+'</td>'
          + '<td>'+esc(k.last_used_at ? fmtTime(k.last_used_at) : '从未')+'</td>'
          + '<td style="white-space:nowrap">'+(k.status === 'active'
              ? '<button class="admbtn" data-ak-rotate="'+esc(k.id)+'" type="button">轮换</button> '
                + '<button class="admbtn" data-ak-revoke="'+esc(k.id)+'" type="button">吊销</button>'
              : '<span class="admmuted">—</span>')+'</td>'
          + '</tr>').join('')
        + '</tbody></table>';
      kb.querySelectorAll('button[data-ak-rotate]').forEach(b=>{ b.onclick = ()=>admRotateAppKey(b.dataset.akRotate); });
      kb.querySelectorAll('button[data-ak-revoke]').forEach(b=>{ b.onclick = ()=>admRevokeAppKey(b.dataset.akRevoke); });
    }
  }
  // 用量与成本
  const ub = $('admAppUsage');
  if(ub){
    const u = d.usage || {}; const calls = u.calls || {}; const t = u.totals || {}; const models = u.by_model || [];
    const fmtCost = c => (c == null) ? '-' : ('¥' + Number(c).toFixed(4));
    let html = '<p class="admmuted">今日消息 ' + esc(String((today.messages)||0)) + ' / 检索 ' + esc(String((today.searches)||0))
      + ' · 近 30 天：消息 ' + esc(String(calls.messages||0)) + ' · 检索 ' + esc(String(calls.searches||0))
      + ' · 上传 ' + esc(String(calls.uploads||0))
      + ' · 输入 token ' + esc(String(t.input_tokens||0)) + ' · 输出 token ' + esc(String(t.output_tokens||0))
      + ' · 估算成本 ' + esc(fmtCost(t.cost)) + '</p>';
    const bg = d.budget || {};
    if(bg && bg.level && bg.level !== 'none'){
      const br = [];
      if(bg.limits.tokens != null) br.push('tokens ' + Number(bg.usage.tokens).toLocaleString() + '/' + Number(bg.limits.tokens).toLocaleString()
        + '（' + ((bg.ratios.tokens || 0) * 100).toFixed(1) + '%）');
      if(bg.limits.cny != null) br.push('¥' + Number(bg.usage.cny).toFixed(4) + '/¥' + bg.limits.cny
        + '（' + ((bg.ratios.cny || 0) * 100).toFixed(1) + '%）');
      html += '<p class="admmuted">月度预算（' + esc(bg.period || '') + '）：' + esc(br.join(' · '))
        + ' · 状态 ' + esc(bg.level) + ' · 动作 ' + esc(bg.action) + '</p>';
    }
    if(models.length){
      html += '<table class="admtable"><thead><tr><th>模型</th><th>输入 tokens</th><th>输出 tokens</th><th>估算成本</th></tr></thead><tbody>'
        + models.map(m=>'<tr><td>'+esc(m.model||'-')+'</td><td>'+esc(String(m.input_tokens||0))+'</td>'
          + '<td>'+esc(String(m.output_tokens||0))+'</td><td>'+esc(fmtCost(m.cost))+'</td></tr>').join('')
        + '</tbody></table>';
    }
    ub.innerHTML = html;
  }
}
function admAppShowKey(title, plain){
  const box = $('admAppNewKey'); if(!box) return;
  box.innerHTML = '<div class="keybox"><b>'+esc(title)+'</b><br>'
    + '<code>'+esc(plain)+'</code> '
    + '<button class="admbtn" id="admAppCopyKey" type="button">复制</button><br>'
    + '<span class="admmuted">明文只显示这一次，服务端只存哈希；请立即交给接入方保存。</span></div>';
  const cp = $('admAppCopyKey'); if(cp) cp.onclick = ()=>copyText(plain, cp);
}
async function admAppPost(url, method, payload){
  const box = $('admAppDetailMsg') || $('admAppMsg');
  if(box) box.textContent = '';
  let r; try{ r = await adminFetch(url, {method: method || 'POST', body: JSON.stringify(payload || {})}); }
  catch(e){ if(box) box.innerHTML = '<span style="color:var(--warn)">网络错误：'+esc(String(e))+'</span>'; return null; }
  let d = {};
  try{ d = await r.json(); }catch(e){}
  if(!r.ok){
    let msg = d.detail || ('HTTP '+r.status);
    if(box) box.innerHTML = '<span style="color:var(--warn)">操作失败：'+esc(typeof msg === 'string' ? msg : JSON.stringify(msg))+'</span>';
    return null;
  }
  return d;
}
async function admCreateApp(){
  const name = ($('admAppName').value || '').trim();
  const owner = $('admAppOwner') ? $('admAppOwner').value : '';
  const org = ($('admAppOrg').value || '').trim();
  const scopes = ($('admAppScopes').value || '').trim();
  if(!name){ $('admAppName').focus(); $('admAppMsg').textContent = '请填写应用名称'; return; }
  if(!owner){ $('admAppMsg').innerHTML = '<span style="color:var(--warn)">请先加载用户列表并选择 owner 用户</span>'; return; }
  const payload = {name, owner_id: owner, scopes: scopes || 'chat,files,usage'};
  if(org) payload.org_id = org;
  const btn = $('admAppCreate'); if(btn) btn.disabled = true;
  try{
    const r = await adminFetch('/v1/apps', {method:'POST', body: JSON.stringify(payload)});
    let d = {}; try{ d = await r.json(); }catch(e){}
    if(!r.ok){
      let msg = d.detail || ('HTTP '+r.status);
      $('admAppMsg').innerHTML = '<span style="color:var(--warn)">创建失败：'+esc(typeof msg === 'string' ? msg : JSON.stringify(msg))+'</span>';
      return;
    }
    const app = d.app || {};
    $('admAppName').value = '';
    $('admAppMsg').textContent = '已创建应用：' + (app.name || name) + '（' + (app.id || '') + '）';
    await admLoadApps();
    if(app.id) await admOpenApp(app.id);
  } finally { if(btn) btn.disabled = false; }
}
async function admSaveApp(){
  if(!admAppKey) return;
  const numOrNull = id => { const el = $(id); if(!el) return null; const v = (el.value || '').trim(); return v === '' ? null : Number(v); };
  const payload = {scopes: ($('admAppScopesEdit').value || '').trim(),
                   quota_messages_per_day: numOrNull('admAppQMsg'),
                   quota_searches_per_day: numOrNull('admAppQSearch'),
                   budget_cny: numOrNull('admAppBudgetCny'),
                   budget_tokens: numOrNull('admAppBudgetTokens'),
                   budget_action: ($('admAppBudgetAction') && $('admAppBudgetAction').value) || 'alert'};
  for(const k of ['quota_messages_per_day', 'quota_searches_per_day']){
    const v = payload[k];
    if(v !== null && (!Number.isInteger(v) || v < 0)){ $('admAppDetailMsg').innerHTML = '<span style="color:var(--warn)">配额必须是非负整数（0=不限，留空=继承默认）</span>'; return; }
  }
  if(payload.budget_cny !== null && (!(payload.budget_cny > 0))){ $('admAppDetailMsg').innerHTML = '<span style="color:var(--warn)">月度成本预算必须大于 0（不设请留空）</span>'; return; }
  if(payload.budget_tokens !== null && (!Number.isInteger(payload.budget_tokens) || payload.budget_tokens <= 0)){ $('admAppDetailMsg').innerHTML = '<span style="color:var(--warn)">月度 token 预算必须是正整数（不设请留空）</span>'; return; }
  const d = await admAppPost('/v1/apps/' + encodeURIComponent(admAppKey), 'PATCH', payload);
  if(d){ $('admAppDetailMsg').textContent = '已保存应用设置'; await admLoadApps(); await admLoadAppDetail(); }
}
async function admToggleApp(){
  if(!admAppKey || !admAppCache) return;
  const cur = (admAppCache.app || {}).status || 'active';
  const next = cur === 'active' ? 'disabled' : 'active';
  if(next === 'disabled' && !confirm('停用应用后，该应用所有 Key 立即 401。确认停用？')) return;
  const d = await admAppPost('/v1/apps/' + encodeURIComponent(admAppKey), 'PATCH', {status: next});
  if(d){ await admLoadApps(); await admLoadAppDetail(); $('admAppDetailMsg').textContent = '已' + (next === 'active' ? '启用' : '停用') + '应用'; }
}
async function admDeleteApp(){
  if(!admAppKey) return;
  if(!confirm('删除应用会同时删除其全部 Key（用量历史保留）。确认删除？')) return;
  const d = await admAppPost('/v1/apps/' + encodeURIComponent(admAppKey), 'DELETE', {});
  if(d){ $('admAppMsg').textContent = '已删除应用 ' + admAppKey; admCloseApp(); await admLoadApps(); }
}
async function admCreateAppKey(){
  if(!admAppKey) return;
  const label = ($('admAppKeyLabel').value || '').trim();
  const d = await admAppPost('/v1/apps/' + encodeURIComponent(admAppKey) + '/keys', 'POST', {label});
  if(d){
    $('admAppKeyLabel').value = '';
    admAppShowKey('应用 Key（' + (label || '未命名') + '）', d.api_key || '');
    await admLoadApps(); await admLoadAppDetail();
  }
}
async function admRotateAppKey(kid){
  if(!admAppKey) return;
  if(!confirm('轮换 Key ' + kid + '？旧 Key 在宽限期（默认 24h）内仍可用，之后自动失效。')) return;
  const d = await admAppPost('/v1/apps/' + encodeURIComponent(admAppKey) + '/keys/' + encodeURIComponent(kid) + '/rotate', 'POST', {});
  if(d){ admAppShowKey('轮换后的新 Key（' + kid + '）', d.api_key || ''); await admLoadAppDetail(); }
}
async function admRevokeAppKey(kid){
  if(!admAppKey) return;
  if(!confirm('吊销 Key ' + kid + '？立即失效（含宽限期旧 Key），不可恢复。')) return;
  const d = await admAppPost('/v1/apps/' + encodeURIComponent(admAppKey) + '/keys/' + encodeURIComponent(kid), 'DELETE', {});
  if(d){ $('admAppDetailMsg').textContent = '已吊销 Key ' + kid; await admLoadApps(); await admLoadAppDetail(); }
}
