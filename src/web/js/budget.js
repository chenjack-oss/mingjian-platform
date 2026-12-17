/* 明辨前端 · budget.js —— 预算与成本中心（/v1/budgets 总览）
   app.js 拆分模块 15/15（经典脚本，按 index_v2.html 中的脚本标签顺序加载，共享全局作用域）。
   无构建步骤：改完直接用 `node --check src/web/js/*.js src/web/app.js` 做语法校验。 */

/* ---------- 预算与成本中心（D5-6） ---------- */
async function admLoadBudgets(){
  const box = $('admBudgets'); if(!box) return;
  if(!admTok()){ box.innerHTML = '<p class="admmuted">请先输入管理员令牌。</p>'; if($('admBudgetSummary')) $('admBudgetSummary').textContent=''; return; }
  box.innerHTML = '<p class="admmuted">加载预算状态…</p>';
  let r; try{ r = await adminFetch('/v1/budgets'); }
  catch(e){ box.innerHTML = '<p class="admmuted">网络错误：'+esc(String(e))+'</p>'; return; }
  if(!r.ok){
    let msg = 'HTTP '+r.status; try{ msg = (await r.json()).detail || msg; }catch(e){}
    box.innerHTML = '<p class="admmuted">加载失败：'+esc(msg)+'</p>'; return;
  }
  const d = await r.json(); const rows = d.items || []; const sm = d.summary || {};
  if($('admBudgetSummary')) $('admBudgetSummary').textContent = '（' + (d.month||'') + ' · 共 ' + (sm.total||0)
    + ' · 预警 ' + (sm.warn||0) + ' · 超预算 ' + (sm.over||0) + '）';
  if(!rows.length){ box.innerHTML = '<p class="admmuted">还没有配置预算的部门或应用。可在「应用管理」详情里设应用预算，或在「组织与协作」部门行点「预算」。</p>'; return; }
  const lvLabel = {ok:'正常', warn:'80% 预警', over:'超预算', none:'未设'};
  const actLabel = {alert:'仅告警', downgrade:'降级 direct', block:'拒绝 429'};
  box.innerHTML = '<table class="admtable"><thead><tr>'
    + '<th>主体</th><th>名称</th><th>ID</th><th>限额</th><th>本月已用</th><th>使用率</th><th>状态</th><th>动作</th>'
    + '</tr></thead><tbody>'
    + rows.map(x=>{
        const lim = [], used = [], rat = [];
        if(x.limits && x.limits.tokens != null){
          lim.push('tokens ' + Number(x.limits.tokens).toLocaleString());
          used.push('tokens ' + Number(x.usage.tokens).toLocaleString());
          rat.push('tok ' + ((x.ratios.tokens || 0) * 100).toFixed(1) + '%');
        }
        if(x.limits && x.limits.cny != null){
          lim.push('¥' + x.limits.cny);
          used.push('¥' + Number(x.usage.cny).toFixed(4));
          rat.push('¥ ' + ((x.ratios.cny || 0) * 100).toFixed(1) + '%');
        }
        const cls = x.level === 'ok' ? 'ok' : 'no';
        return '<tr>'
          + '<td>' + (x.subject === 'department' ? '部门' : '应用') + '</td>'
          + '<td>' + esc(x.name || '-') + '</td>'
          + '<td><code>' + esc(x.id || '') + '</code></td>'
          + '<td>' + esc(lim.join(' / ') || '-') + '</td>'
          + '<td>' + esc(used.join(' / ') || '-') + '</td>'
          + '<td>' + esc(rat.join(' / ') || '-') + '</td>'
          + '<td><span class="st ' + cls + '">' + esc(lvLabel[x.level] || x.level) + '</span></td>'
          + '<td>' + esc(actLabel[x.action] || x.action || '-') + '</td>'
          + '</tr>';
      }).join('')
    + '</tbody></table>';
}
function renderAdmin(){
  const tokEl = $('admToken');
  if(tokEl && !tokEl.value) tokEl.value = admTok();
  renderAdminModels();
  renderAdminKb();
  if(admTok()){ admLoadUsers(); admLoadFeedback(); admLoadPrompts(); admLoadApps(); admLoadBudgets(); }
  else {
    $('admUsers').innerHTML = '<p class="admmuted">输入管理员令牌后加载。</p>';
    $('admUserCount').textContent='';
    $('admFeedback').innerHTML = '<p class="admmuted">输入管理员令牌后加载。</p>';
    $('admFbSummary').textContent='';
    if($('admPrompts')) $('admPrompts').innerHTML = '<p class="admmuted">输入管理员令牌后加载。</p>';
    if($('admPromptSummary')) $('admPromptSummary').textContent='';
    if($('admApps')) $('admApps').innerHTML = '<p class="admmuted">输入管理员令牌后加载。</p>';
    if($('admAppSummary')) $('admAppSummary').textContent='';
    if($('admBudgets')) $('admBudgets').innerHTML = '<p class="admmuted">输入管理员令牌后加载。</p>';
    if($('admBudgetSummary')) $('admBudgetSummary').textContent='';
    admClosePrompt();
    admCloseApp();
  }
}
