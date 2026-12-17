/* 明辨前端 · orgs.js —— 组织与协作（组织 CRUD / 成员 / 租户配额 / 部门树 / 组织预算）
   app.js 拆分模块 11/15（经典脚本，按 index_v2.html 中的脚本标签顺序加载，共享全局作用域）。
   无构建步骤：改完直接用 `node --check src/web/js/*.js src/web/app.js` 做语法校验。 */

/* ---------- 组织与协作（P-6 多租户） ---------- */
let curOrgId = '', curOrgRole = '';
async function renderOrgs(){
  const box = $('orgList'); if(!box) return;
  box.innerHTML = '<p class="admmuted">加载中…</p>';
  try{
    const r = await api('/v1/orgs');
    if(!r.ok){ box.innerHTML = '<p class="admmuted">加载失败（HTTP '+r.status+'）</p>'; return; }
    const d = await r.json(); const rows = d.orgs || [];
    if(!rows.length){
      box.innerHTML = '<p class="admmuted">还没有加入任何组织。创建一个，或把用户 ID 提供给组织管理员邀请加入。</p>';
      return;
    }
    box.innerHTML = '<table class="admtable"><thead><tr>'
      + '<th>组织名称</th><th>组织 ID</th><th>我的角色</th><th>创建时间</th><th>操作</th>'
      + '</tr></thead><tbody>'
      + rows.map(o=>'<tr>'
        + '<td>'+esc(o.name || '-')+'</td>'
        + '<td><code>'+esc(o.id || '')+'</code></td>'
        + '<td>'+esc(o.role || 'member')+'</td>'
        + '<td>'+esc(fmtTime(o.created_at))+'</td>'
        + '<td><button class="admbtn" data-org-open="'+esc(o.id || '')+'" data-org-name="'+esc(o.name || o.id || '')+'" data-org-role="'+esc(o.role || '')+'" type="button">查看</button>'
        + (o.role === 'owner' ? ' <button class="admbtn" data-org-del="'+esc(o.id || '')+'" data-org-name="'+esc(o.name || o.id || '')+'" type="button">删除</button>' : '')
        + '</td></tr>').join('')
      + '</tbody></table>';
    box.querySelectorAll('button[data-org-open]').forEach(b=>{
      b.onclick = ()=>openOrg(b.dataset.orgOpen, b.dataset.orgName, b.dataset.orgRole);
    });
    box.querySelectorAll('button[data-org-del]').forEach(b=>{
      b.onclick = async ()=>{
        if(!confirm('确认删除组织「' + b.dataset.orgName + '」？成员关系与组织级记忆会一并清理。')) return;
        b.disabled = true;
        try{
          const rr = await api('/v1/orgs/' + encodeURIComponent(b.dataset.orgDel), {method:'DELETE'});
          if(rr.ok){
            if(curOrgId === b.dataset.orgDel) closeOrgDetail();
            await renderOrgs();
          }else{
            b.disabled = false;
            let msg = 'HTTP '+rr.status; try{ msg = (await rr.json()).detail || msg; }catch(e){}
            $('orgMsg').innerHTML = '<span style="color:var(--warn)">删除失败：'+esc(msg)+'</span>';
          }
        }catch(e){
          b.disabled = false;
          $('orgMsg').innerHTML = '<span style="color:var(--warn)">删除失败：'+esc(String(e))+'</span>';
        }
      };
    });
  }catch(e){ box.innerHTML = '<p class="admmuted">加载失败：'+esc(String(e))+'</p>'; }
}
function closeOrgDetail(){
  curOrgId = ''; curOrgRole = '';
  const p = $('orgDetailPanel'); if(p) p.style.display = 'none';
}
async function orgCreate(){
  const name = ($('orgName').value || '').trim();
  if(!name){ $('orgName').focus(); return; }
  const btn = $('orgCreate'); btn.disabled = true;
  try{
    const r = await api('/v1/orgs', {method:'POST', body: JSON.stringify({name})});
    if(!r.ok){
      let msg = 'HTTP '+r.status; try{ msg = (await r.json()).detail || msg; }catch(e){}
      $('orgMsg').innerHTML = '<span style="color:var(--warn)">创建失败：'+esc(msg)+'</span>';
      return;
    }
    const d = await r.json(); const org = d.org || {};
    $('orgName').value = '';
    $('orgMsg').textContent = '已创建组织：' + (org.name || name);
    await renderOrgs();
    if(org.id) await openOrg(org.id, org.name || name, 'owner');
  }catch(e){
    $('orgMsg').innerHTML = '<span style="color:var(--warn)">创建失败：'+esc(String(e))+'</span>';
  }finally{ btn.disabled = false; }
}
async function openOrg(id, name, role){
  curOrgId = id; curOrgRole = role || '';
  $('orgDetailPanel').style.display = 'block';
  $('orgDetailTitle').textContent = '（' + (name || '') + ' · ' + id + ' · 我的角色 ' + (role || 'member') + '）';
  await orgLoadDetail();
}
async function orgLoadDetail(){
  if(!curOrgId) return;
  const mid = $('orgMembers');
  mid.innerHTML = '<p class="admmuted">加载成员…</p>';
  try{
    const r = await api('/v1/orgs/' + encodeURIComponent(curOrgId));
    if(!r.ok){ mid.innerHTML = '<p class="admmuted">成员加载失败（HTTP '+r.status+'）</p>'; }
    else{
      const d = await r.json(); const members = d.members || [];
      if(!members.length){ mid.innerHTML = '<p class="admmuted">暂无成员。</p>'; }
      else{
        mid.innerHTML = '<table class="admtable"><thead><tr>'
          + '<th>姓名</th><th>用户 ID</th><th>角色</th><th>加入时间</th><th>操作</th>'
          + '</tr></thead><tbody>'
          + members.map(m=>'<tr>'
            + '<td>'+esc(m.name || '-')+'</td>'
            + '<td><code>'+esc(m.user_id || '')+'</code></td>'
            + '<td>'+esc(m.role || '')+'</td>'
            + '<td>'+esc(fmtTime(m.created_at))+'</td>'
            + '<td>' + (m.role === 'owner' ? '<span class="admmuted">owner 不可改/移除</span>'
              : '<select data-mrole="'+esc(m.user_id || '')+'">'
                + '<option value="member"'+(m.role === 'member' ? ' selected' : '')+'>member</option>'
                + '<option value="admin"'+(m.role === 'admin' ? ' selected' : '')+'>admin</option>'
                + '</select> '
                + '<button class="admbtn" data-mdel="'+esc(m.user_id || '')+'" data-mname="'+esc(m.name || m.user_id || '')+'" type="button">移除</button>')
            + '</td></tr>').join('')
          + '</tbody></table>';
        mid.querySelectorAll('select[data-mrole]').forEach(sel=>{
          sel.onchange = async ()=>{
            try{
              const rr = await api('/v1/orgs/' + encodeURIComponent(curOrgId) + '/members/'
                                   + encodeURIComponent(sel.dataset.mrole),
                                   {method:'PATCH', body: JSON.stringify({role: sel.value})});
              if(rr.ok){ $('orgMsg2').textContent = ''; await orgLoadDetail(); }
              else{
                let msg = 'HTTP '+rr.status; try{ msg = (await rr.json()).detail || msg; }catch(e){}
                $('orgMsg2').innerHTML = '<span style="color:var(--warn)">修改角色失败：'+esc(msg)+'</span>';
                await orgLoadDetail();
              }
            }catch(e){ $('orgMsg2').innerHTML = '<span style="color:var(--warn)">修改角色失败：'+esc(String(e))+'</span>'; }
          };
        });
        mid.querySelectorAll('button[data-mdel]').forEach(b=>{
          b.onclick = async ()=>{
            if(!confirm('移除成员「' + b.dataset.mname + '」？')) return;
            b.disabled = true;
            try{
              const rr = await api('/v1/orgs/' + encodeURIComponent(curOrgId) + '/members/'
                                   + encodeURIComponent(b.dataset.mdel), {method:'DELETE'});
              if(rr.ok){ $('orgMsg2').textContent = ''; await orgLoadDetail(); }
              else{
                b.disabled = false;
                let msg = 'HTTP '+rr.status; try{ msg = (await rr.json()).detail || msg; }catch(e){}
                $('orgMsg2').innerHTML = '<span style="color:var(--warn)">移除失败：'+esc(msg)+'</span>';
              }
            }catch(e){
              b.disabled = false;
              $('orgMsg2').innerHTML = '<span style="color:var(--warn)">移除失败：'+esc(String(e))+'</span>';
            }
          };
        });
      }
    }
  }catch(e){ mid.innerHTML = '<p class="admmuted">成员加载失败：'+esc(String(e))+'</p>'; }
  const ub = $('orgUsage');
  ub.innerHTML = '<p class="admmuted">加载中…</p>';
  try{
    const ur = await api('/v1/orgs/' + encodeURIComponent(curOrgId) + '/usage');
    if(!ur.ok){ ub.innerHTML = '<p class="admmuted">用量加载失败（HTTP '+ur.status+'）</p>'; }
    else{
      const u = await ur.json(); const t = u.totals || {}; const models = u.by_model || [];
      const fmtCost = c => (c == null) ? '-' : ('¥' + Number(c).toFixed(4));
      ub.innerHTML = '<p class="admmuted">成员数 ' + esc(String(u.member_count == null ? '-' : u.member_count))
        + ' · 输入 token ' + esc(String(t.input_tokens || 0))
        + ' · 输出 token ' + esc(String(t.output_tokens || 0))
        + ' · 估算成本 ' + esc(fmtCost(t.cost)) + '</p>'
        + (models.length
            ? '<table class="admtable"><thead><tr><th>模型</th><th>输入 tokens</th><th>输出 tokens</th><th>估算成本</th></tr></thead><tbody>'
              + models.map(m=>'<tr><td>'+esc(m.model || '-')+'</td><td>'+esc(String(m.input_tokens || 0))
                  +'</td><td>'+esc(String(m.output_tokens || 0))+'</td><td>'+esc(fmtCost(m.cost))+'</td></tr>').join('')
              + '</tbody></table>'
            : '<p class="admmuted">暂无 token 用量记录。</p>');
    }
  }catch(e){ ub.innerHTML = '<p class="admmuted">用量加载失败：'+esc(String(e))+'</p>'; }
  await orgLoadDepts();
  await orgLoadQuota();
}
async function orgLoadQuota(){
  const box = $('orgQuotaInfo'); if(!box || !curOrgId) return;
  box.innerHTML = '<p class="admmuted">加载配额…</p>';
  try{
    const r = await api('/v1/orgs/' + encodeURIComponent(curOrgId) + '/quota');
    if(!r.ok){ box.innerHTML = '<p class="admmuted">配额加载失败（HTTP '+r.status+'）</p>'; return; }
    const d = await r.json();
    const eff = d.effective || {}, cfg = d.configured || {}, today = d.today || {};
    const canEdit = !!d.can_edit;
    const inpM = $('orgQuotaMsg'), inpS = $('orgQuotaSearch'), btn = $('orgQuotaSave');
    if(inpM){
      inpM.value = (cfg.messages_per_day == null ? '' : String(cfg.messages_per_day));
      inpM.disabled = !canEdit;
      inpM.placeholder = '每日消息上限（留空=平台默认 ' + ((eff.messages && eff.messages.default_limit != null) ? eff.messages.default_limit : '-') + '）';
    }
    if(inpS){
      inpS.value = (cfg.searches_per_day == null ? '' : String(cfg.searches_per_day));
      inpS.disabled = !canEdit;
      inpS.placeholder = '每日检索上限（留空=平台默认 ' + ((eff.searches && eff.searches.default_limit != null) ? eff.searches.default_limit : '-') + '）';
    }
    if(btn) btn.disabled = !canEdit;
    if($('orgQuotaHint')) $('orgQuotaHint').textContent = canEdit ? '（可编辑）' : '（只读：仅 owner/admin 可改）';
    const fmtQ = (b, used) => {
      if(!b) return '-';
      if(b.unlimited) return '今日已用 ' + used + ' / 不限制';
      const src = (b.source === 'org') ? '租户自定义' : '平台默认';
      return '今日已用 ' + used + ' / 上限 ' + b.limit + '（剩余 ' + b.remaining + '，' + src + '）';
    };
    let html = '<p class="admmuted">消息：' + esc(fmtQ(eff.messages, today.messages || 0))
      + ' · 检索：' + esc(fmtQ(eff.searches, today.searches || 0)) + '</p>';
    const rows = d.members_today || [];
    if(rows.length){
      html += '<table class="admtable"><thead><tr><th>成员</th><th>用户 ID</th><th>今日消息</th><th>今日检索</th></tr></thead><tbody>'
        + rows.map(x=>'<tr><td>'+esc(x.name || '-')+'</td><td><code>'+esc(x.user_id || '')+'</code></td>'
          + '<td>'+esc(String(x.messages || 0))+'</td><td>'+esc(String(x.searches || 0))+'</td></tr>').join('')
        + '</tbody></table>';
    }else{
      html += '<p class="admmuted">今日还没有租户上下文消耗（成员带 X-Org-Id 的请求才计入本池）。</p>';
    }
    box.innerHTML = html;
  }catch(e){ box.innerHTML = '<p class="admmuted">配额加载失败：'+esc(String(e))+'</p>'; }
}
async function orgSaveQuota(){
  if(!curOrgId) return;
  const numOrNull = id => { const el = $(id); if(!el) return null; const v = (el.value || '').trim(); return v === '' ? null : Number(v); };
  const payload = {quota_messages_per_day: numOrNull('orgQuotaMsg'),
                   quota_searches_per_day: numOrNull('orgQuotaSearch')};
  for(const k of Object.keys(payload)){
    const v = payload[k];
    if(v !== null && (!Number.isInteger(v) || v < 0)){
      $('orgQuotaMsgBox').innerHTML = '<span style="color:var(--warn)">配额必须是非负整数（0=不限制，留空=继承平台默认）</span>';
      return;
    }
  }
  const btn = $('orgQuotaSave'); if(btn) btn.disabled = true;
  try{
    const r = await api('/v1/orgs/' + encodeURIComponent(curOrgId) + '/quota',
                        {method:'PATCH', body: JSON.stringify(payload)});
    if(r.ok){
      $('orgQuotaMsgBox').textContent = '已保存租户配额（立即生效，用量按 UTC 0 点重置）';
      await orgLoadQuota();
    }else{
      let msg = 'HTTP ' + r.status; try{ msg = (await r.json()).detail || msg; }catch(e){}
      $('orgQuotaMsgBox').innerHTML = '<span style="color:var(--warn)">保存失败：'+esc(msg)+'</span>';
    }
  }catch(e){
    $('orgQuotaMsgBox').innerHTML = '<span style="color:var(--warn)">保存失败：'+esc(String(e))+'</span>';
  }finally{ if(btn && !$('orgQuotaMsg').disabled) btn.disabled = false; }
}
let orgDeptsCache = [];
function deptDepth(d){ return Math.max(0, String(d.path || '').split('/').filter(Boolean).length - 1); }
function deptBudgetText(d){
  const parts = [];
  if(d.budget_cny != null) parts.push('¥' + d.budget_cny);
  if(d.budget_tokens != null) parts.push(Number(d.budget_tokens).toLocaleString() + ' tok');
  if(!parts.length) return '—';
  const a = d.budget_action || 'alert';
  return parts.join(' / ') + ' · ' + ({alert:'仅告警', downgrade:'降级', block:'拒绝'}[a] || a);
}
function deptIdPrefix(uid){ return uid ? uid.slice(0, 9) + '…' : ''; }
async function orgLoadDepts(){
  const box = $('orgDepts'); if(!box || !curOrgId) return;
  box.innerHTML = '<p class="admmuted">加载部门…</p>';
  try{
    const r = await api('/v1/orgs/' + encodeURIComponent(curOrgId) + '/departments');
    if(!r.ok){ box.innerHTML = '<p class="admmuted">部门加载失败（HTTP '+r.status+'）</p>'; return; }
    const d = await r.json(); const rows = d.departments || [];
    orgDeptsCache = rows;
    $('orgDeptCount').textContent = '（' + rows.length + ' 个）';
    const fill = (sel, includeEmpty) => {
      if(!sel) return;
      const old = sel.value;
      sel.innerHTML = (includeEmpty ? '<option value="">（顶级部门）</option>' : '')
        + rows.map(x=>'<option value="'+esc(x.id)+'">'+esc('　'.repeat(deptDepth(x)) + x.name) + '</option>').join('');
      if(old && rows.some(x=>x.id === old)) sel.value = old;
    };
    fill($('orgDeptParent'), true);
    fill($('orgAssignDept'), false);
    if(!rows.length){ box.innerHTML = '<p class="admmuted">暂无部门，可在上方新建（如「技术部」→ 子部门「算法组」）。</p>'; return; }
    box.innerHTML = '<table class="admtable"><thead><tr>'
      + '<th>部门</th><th>ID</th><th>成员数</th><th>月预算（配置）</th><th>操作</th>'
      + '</tr></thead><tbody>'
      + rows.map(x=>{
          const depth = deptDepth(x);
          return '<tr>'
            + '<td>' + esc('　'.repeat(depth) + (depth ? '└ ' : '') + x.name) + '</td>'
            + '<td><code>' + esc(x.id) + '</code></td>'
            + '<td>' + esc(String(x.member_count == null ? 0 : x.member_count)) + '</td>'
            + '<td>' + esc(deptBudgetText(x)) + '</td>'
            + '<td style="white-space:nowrap">'
              + '<button class="admbtn" data-drename="'+esc(x.id)+'" data-dname="'+esc(x.name)+'" type="button">改名</button> '
              + '<button class="admbtn" data-dbudget="'+esc(x.id)+'" type="button">预算</button> '
              + '<button class="admbtn" data-ddel="'+esc(x.id)+'" data-dname="'+esc(x.name)+'" type="button">删除</button>'
            + '</td></tr>';
        }).join('')
      + '</tbody></table>';
    box.querySelectorAll('button[data-drename]').forEach(b=>{
      b.onclick = async ()=>{
        const name = prompt('部门新名称', b.dataset.dname);
        if(name == null) return;
        const nm = name.trim(); if(!nm){ $('orgDeptMsg').textContent = '名称不能为空'; return; }
        try{
          const rr = await api('/v1/orgs/' + encodeURIComponent(curOrgId) + '/departments/' + encodeURIComponent(b.dataset.drename),
                               {method:'PATCH', body: JSON.stringify({name: nm})});
          if(rr.ok){ $('orgDeptMsg').textContent = '已改名：' + nm; await orgLoadDepts(); }
          else{
            let msg = 'HTTP '+rr.status; try{ msg = (await rr.json()).detail || msg; }catch(e){}
            $('orgDeptMsg').innerHTML = '<span style="color:var(--warn)">改名失败：'+esc(msg)+'</span>';
          }
        }catch(e){ $('orgDeptMsg').innerHTML = '<span style="color:var(--warn)">改名失败：'+esc(String(e))+'</span>'; }
      };
    });
    box.querySelectorAll('button[data-dbudget]').forEach(b=>{
      b.onclick = async ()=>{
        const cur = (orgDeptsCache || []).find(x=>x.id === b.dataset.dbudget) || {};
        const cnyIn = prompt('部门月度成本预算（元；留空=不设）', cur.budget_cny == null ? '' : String(cur.budget_cny));
        if(cnyIn == null) return;
        const tokIn = prompt('部门月度 token 预算（正整数；留空=不设）', cur.budget_tokens == null ? '' : String(cur.budget_tokens));
        if(tokIn == null) return;
        const actIn = prompt('超预算动作：alert（仅告警）/ downgrade（降级 direct）/ block（拒绝 429）', cur.budget_action || 'alert');
        if(actIn == null) return;
        const act = (actIn || '').trim() || 'alert';
        if(!['alert','downgrade','block'].includes(act)){ $('orgDeptMsg').innerHTML = '<span style="color:var(--warn)">超预算动作必须是 alert / downgrade / block</span>'; return; }
        const payload = {budget_cny: cnyIn.trim() === '' ? null : Number(cnyIn),
                         budget_tokens: tokIn.trim() === '' ? null : Number(tokIn),
                         budget_action: act};
        if(payload.budget_cny !== null && (!(payload.budget_cny > 0))){ $('orgDeptMsg').innerHTML = '<span style="color:var(--warn)">成本预算必须大于 0（不设请留空）</span>'; return; }
        if(payload.budget_tokens !== null && (!Number.isInteger(payload.budget_tokens) || payload.budget_tokens <= 0)){ $('orgDeptMsg').innerHTML = '<span style="color:var(--warn)">token 预算必须是正整数（不设请留空）</span>'; return; }
        try{
          const rr = await api('/v1/orgs/' + encodeURIComponent(curOrgId) + '/departments/' + encodeURIComponent(b.dataset.dbudget),
                               {method:'PATCH', body: JSON.stringify(payload)});
          if(rr.ok){ $('orgDeptMsg').textContent = '已更新部门预算：' + (cur.name || b.dataset.dbudget); await orgLoadDepts(); }
          else{
            let msg = 'HTTP ' + rr.status; try{ msg = (await rr.json()).detail || msg; }catch(e){}
            $('orgDeptMsg').innerHTML = '<span style="color:var(--warn)">预算保存失败：' + esc(msg) + '</span>';
          }
        }catch(e){ $('orgDeptMsg').innerHTML = '<span style="color:var(--warn)">预算保存失败：' + esc(String(e)) + '</span>'; }
      };
    });
    box.querySelectorAll('button[data-ddel]').forEach(b=>{
      b.onclick = async ()=>{
        if(!confirm('删除部门「' + b.dataset.dname + '」？有子部门或成员时会被拒绝。')) return;
        try{
          const rr = await api('/v1/orgs/' + encodeURIComponent(curOrgId) + '/departments/' + encodeURIComponent(b.dataset.ddel),
                               {method:'DELETE'});
          if(rr.ok){ $('orgDeptMsg').textContent = '已删除部门 ' + b.dataset.dname; await orgLoadDepts(); }
          else{
            let msg = 'HTTP '+rr.status; try{ msg = (await rr.json()).detail || msg; }catch(e){}
            $('orgDeptMsg').innerHTML = '<span style="color:var(--warn)">删除失败：'+esc(msg)+'</span>';
          }
        }catch(e){ $('orgDeptMsg').innerHTML = '<span style="color:var(--warn)">删除失败：'+esc(String(e))+'</span>'; }
      };
    });
  }catch(e){ box.innerHTML = '<p class="admmuted">部门加载失败：'+esc(String(e))+'</p>'; }
}
async function orgCreateDept(){
  if(!curOrgId) return;
  const name = ($('orgDeptName').value || '').trim();
  const parent_id = $('orgDeptParent').value || null;
  if(!name){ $('orgDeptName').focus(); $('orgDeptMsg').textContent = '请填写部门名称'; return; }
  const btn = $('orgDeptCreate'); btn.disabled = true;
  try{
    const r = await api('/v1/orgs/' + encodeURIComponent(curOrgId) + '/departments',
                        {method:'POST', body: JSON.stringify({name, parent_id})});
    if(!r.ok){
      let msg = 'HTTP '+r.status; try{ msg = (await r.json()).detail || msg; }catch(e){}
      $('orgDeptMsg').innerHTML = '<span style="color:var(--warn)">创建失败：'+esc(msg)+'</span>';
      return;
    }
    $('orgDeptName').value = '';
    await orgLoadDepts();
    $('orgDeptMsg').textContent = '已创建部门 ' + name;
  }catch(e){
    $('orgDeptMsg').innerHTML = '<span style="color:var(--warn)">创建失败：'+esc(String(e))+'</span>';
  }finally{ btn.disabled = false; }
}
async function orgAssignDept(){
  if(!curOrgId) return;
  const uid = ($('orgAssignUser').value || '').trim();
  const did = $('orgAssignDept').value;
  if(!uid){ $('orgAssignUser').focus(); $('orgAssignMsg').textContent = '请填写用户 ID'; return; }
  if(!did){ $('orgAssignMsg').textContent = '请先创建并选择部门'; return; }
  const btn = $('orgAssignBtn'); btn.disabled = true;
  try{
    const r = await api('/v1/orgs/' + encodeURIComponent(curOrgId) + '/departments/' + encodeURIComponent(did) + '/members',
                        {method:'POST', body: JSON.stringify({user_id: uid})});
    if(!r.ok){
      let msg = 'HTTP '+r.status; try{ msg = (await r.json()).detail || msg; }catch(e){}
      $('orgAssignMsg').innerHTML = '<span style="color:var(--warn)">分配失败：'+esc(msg)+'</span>';
      return;
    }
    const selOpt = $('orgAssignDept').selectedOptions && $('orgAssignDept').selectedOptions[0];
    const deptName = selOpt ? (selOpt.textContent || '').replace(/^[　\s]+/, '').trim() : did;
    $('orgAssignUser').value = '';
    await orgLoadDepts();
    $('orgAssignMsg').textContent = '已把 ' + uid + ' 分配到「' + deptName + '」';
  }catch(e){
    $('orgAssignMsg').innerHTML = '<span style="color:var(--warn)">分配失败：'+esc(String(e))+'</span>';
  }finally{ btn.disabled = false; }
}
async function orgAddMember(){
  if(!curOrgId) return;
  const uid = ($('orgMemberId').value || '').trim();
  const role = $('orgMemberRole').value || 'member';
  if(!uid){ $('orgMemberId').focus(); return; }
  const btn = $('orgAddMember'); btn.disabled = true;
  try{
    const r = await api('/v1/orgs/' + encodeURIComponent(curOrgId) + '/members',
                        {method:'POST', body: JSON.stringify({user_id: uid, role})});
    if(!r.ok){
      let msg = 'HTTP '+r.status; try{ msg = (await r.json()).detail || msg; }catch(e){}
      $('orgMsg2').innerHTML = '<span style="color:var(--warn)">添加失败：'+esc(msg)+'</span>';
      return;
    }
    $('orgMemberId').value = '';
    $('orgMsg2').textContent = '已添加成员 ' + uid;
    await orgLoadDetail();
  }catch(e){
    $('orgMsg2').innerHTML = '<span style="color:var(--warn)">添加失败：'+esc(String(e))+'</span>';
  }finally{ btn.disabled = false; }
}
