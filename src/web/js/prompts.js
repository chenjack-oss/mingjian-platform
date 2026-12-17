/* 明辨前端 · prompts.js —— Prompt 资产与发布（版本 / 灰度 / 回滚）
   app.js 拆分模块 13/15（经典脚本，按 index_v2.html 中的脚本标签顺序加载，共享全局作用域）。
   无构建步骤：改完直接用 `node --check src/web/js/*.js src/web/app.js` 做语法校验。 */

/* ---------- Prompt 资产与发布（D1-2） ---------- */
let admPromptKey = '';
async function admLoadPrompts(){
  const box = $('admPrompts'); if(!box) return;
  if(!admTok()){ box.innerHTML = '<p class="admmuted">请先输入管理员令牌。</p>'; if($('admPromptSummary')) $('admPromptSummary').textContent=''; return; }
  box.innerHTML = '<p class="admmuted">加载中…</p>';
  let r; try{ r = await adminFetch('/v1/prompts'); }
  catch(e){ box.innerHTML = '<p class="admmuted">网络错误：'+esc(String(e))+'</p>'; return; }
  if(!r.ok){
    let msg = 'HTTP '+r.status; try{ msg = (await r.json()).detail || msg; }catch(e){}
    box.innerHTML = '<p class="admmuted">加载失败：'+esc(msg)+'</p>'; return;
  }
  const d = await r.json(); const rows = d.prompts || [];
  if($('admPromptSummary')) $('admPromptSummary').textContent = '（' + rows.length + ' 个资产）';
  box.innerHTML = '<table class="admtable"><thead><tr>'
    + '<th>Key</th><th>名称</th><th>生产版本</th><th>灰度</th><th>版本数</th><th>操作</th>'
    + '</tr></thead><tbody>'
    + rows.map(p=>'<tr>'
      + '<td><code>'+esc(p.key)+'</code></td>'
      + '<td>'+esc(p.name||'')+'</td>'
      + '<td>'+(p.production ? ('v'+esc(String(p.production.version))+' <span class="admmuted">'+esc(String(p.production.chars))+' 字</span>') : '<span style="color:var(--warn)">无</span>')+'</td>'
      + '<td>'+(p.canary ? ('v'+esc(String(p.canary.version))+' · '+esc(String(p.canary.rollout_pct))+'%') : '<span class="admmuted">—</span>')+'</td>'
      + '<td>'+esc(String(p.versions_count||0))+'</td>'
      + '<td><button class="admbtn" data-prompt-open="'+esc(p.key)+'" type="button">查看 / 发布</button></td>'
      + '</tr>').join('')
    + '</tbody></table>';
  box.querySelectorAll('button[data-prompt-open]').forEach(b=>{
    b.onclick = ()=>admOpenPrompt(b.dataset.promptOpen);
  });
}
async function admOpenPrompt(key){
  admPromptKey = key;
  const panel = $('admPromptDetail'); if(panel) panel.style.display = '';
  if($('admPromptMsg')) $('admPromptMsg').textContent = '';
  if($('admPromptNew')) $('admPromptNew').value = '';
  if($('admPromptNote')) $('admPromptNote').value = '';
  await admLoadPromptDetail();
}
function admClosePrompt(){
  admPromptKey = '';
  const p = $('admPromptDetail'); if(p) p.style.display = 'none';
}
async function admLoadPromptDetail(){
  if(!admPromptKey) return;
  const box = $('admPromptVersions'); if(!box) return;
  box.innerHTML = '<p class="admmuted">加载版本…</p>';
  let r; try{ r = await adminFetch('/v1/prompts/' + encodeURIComponent(admPromptKey)); }
  catch(e){ box.innerHTML = '<p class="admmuted">网络错误：'+esc(String(e))+'</p>'; return; }
  if(!r.ok){
    let msg = 'HTTP '+r.status; try{ msg = (await r.json()).detail || msg; }catch(e){}
    box.innerHTML = '<p class="admmuted">加载失败：'+esc(msg)+'</p>'; return;
  }
  const d = await r.json(); const p = d.prompt || {}; const vs = p.versions || [];
  if($('admPromptWho')) $('admPromptWho').textContent = '资产：' + (p.name||'') + '（' + (p.key||'') + '）· ' + (p.description||'');
  if(!vs.length){ box.innerHTML = '<p class="admmuted">暂无版本。</p>'; return; }
  const stateLabel = {production:'生产（全量）', canary:'灰度中', draft:'草稿', archived:'历史'};
  box.innerHTML = '<table class="admtable"><thead><tr>'
    + '<th>版本</th><th>状态</th><th>灰度</th><th>字符</th><th>变更说明</th><th>创建</th><th>操作</th>'
    + '</tr></thead><tbody>'
    + vs.slice().reverse().map(v=>{
        const st = v.state || 'draft';
        const acts = [];
        if(st !== 'production') acts.push('<button class="admbtn" data-pv-promote="'+esc(String(v.version))+'" type="button">设为生产</button>');
        if(st !== 'production' && st !== 'canary') acts.push('<button class="admbtn" data-pv-canary="'+esc(String(v.version))+'" type="button">灰度</button>');
        return '<tr>'
          + '<td><b>v'+esc(String(v.version))+'</b></td>'
          + '<td>'+esc(stateLabel[st] || st)+'</td>'
          + '<td>'+esc(st === 'canary' ? (String(v.rollout_pct)+'%') : '—')+'</td>'
          + '<td>'+esc(String(v.chars || 0))+'</td>'
          + '<td class="wrap">'+esc(v.note || '-')+'</td>'
          + '<td>'+esc(fmtTime(v.created_at))+'</td>'
          + '<td style="white-space:nowrap">'+(acts.join(' ') || '<span class="admmuted">—</span>')+'</td>'
          + '</tr>';
      }).join('')
    + '</tbody></table>';
  box.querySelectorAll('button[data-pv-promote]').forEach(b=>{
    b.onclick = async ()=>{
      if(!confirm('确认把 v' + b.dataset.pvPromote + ' 设为生产版本？全量用户生效（多实例缓存 ≤5s）。')) return;
      await admPromptPost('/v1/prompts/' + encodeURIComponent(admPromptKey) + '/versions/'
                          + encodeURIComponent(b.dataset.pvPromote) + '/promote', {});
    };
  });
  box.querySelectorAll('button[data-pv-canary]').forEach(b=>{
    b.onclick = async ()=>{
      const pctRaw = prompt('灰度比例（1~99 的整数，按用户确定性分桶）', '10');
      if(pctRaw == null) return;
      const pct = parseInt(pctRaw, 10);
      if(!Number.isInteger(pct) || pct < 1 || pct > 99){
        if($('admPromptMsg')) $('admPromptMsg').innerHTML = '<span style="color:var(--warn)">灰度比例必须是 1~99 的整数</span>';
        return;
      }
      await admPromptPost('/v1/prompts/' + encodeURIComponent(admPromptKey) + '/versions/'
                          + encodeURIComponent(b.dataset.pvCanary) + '/canary', {rollout_pct: pct});
    };
  });
}
async function admPromptPost(url, payload){
  if($('admPromptMsg')) $('admPromptMsg').textContent = '';
  let r; try{ r = await adminFetch(url, {method:'POST', body: JSON.stringify(payload)}); }
  catch(e){ if($('admPromptMsg')) $('admPromptMsg').innerHTML = '<span style="color:var(--warn)">网络错误：'+esc(String(e))+'</span>'; return; }
  if(!r.ok){
    let msg = 'HTTP '+r.status; try{ msg = (await r.json()).detail || msg; }catch(e){}
    if($('admPromptMsg')) $('admPromptMsg').innerHTML = '<span style="color:var(--warn)">操作失败：'+esc(msg)+'</span>';
    return;
  }
  const d = await r.json();
  if($('admPromptMsg')) $('admPromptMsg').textContent = '已执行：' + (d.status || 'ok');
  await admLoadPrompts();
  await admLoadPromptDetail();
}
async function admCreatePromptVersion(){
  if(!admPromptKey) return;
  const content = $('admPromptNew') ? $('admPromptNew').value : '';
  const note = $('admPromptNote') ? ($('admPromptNote').value || '').trim() : '';
  if(!content.trim()){
    if($('admPromptMsg')) $('admPromptMsg').innerHTML = '<span style="color:var(--warn)">正文不能为空</span>';
    return;
  }
  const btn = $('admPromptCreate'); if(btn) btn.disabled = true;
  try{
    await admPromptPost('/v1/prompts/' + encodeURIComponent(admPromptKey) + '/versions',
                        {content, note});
    if($('admPromptNew')) $('admPromptNew').value = '';
    if($('admPromptNote')) $('admPromptNote').value = '';
  } finally { if(btn) btn.disabled = false; }
}
async function admPromptRollback(){
  if(!admPromptKey) return;
  if(!confirm('确认取消当前灰度？没有灰度时回滚到上一个历史版本。')) return;
  await admPromptPost('/v1/prompts/' + encodeURIComponent(admPromptKey) + '/rollback', {});
}
