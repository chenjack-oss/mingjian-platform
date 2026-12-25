/* 明辨前端 · artifacts.js —— 产物下载（write_document 生成的 .md 与上传文件）、引用来源与片段高亮、状态行
   app.js 拆分模块 4/15（经典脚本，按 index_v2.html 中的脚本标签顺序加载，共享全局作用域）。
   无构建步骤：改完直接用 `node --check src/web/js/*.js src/web/app.js` 做语法校验。 */

/* ---------- 产物下载（write_document 生成的 .md）---------- */
function fmtSize(n){
  n = Number(n||0);
  if(n < 1024) return n+'B';
  if(n < 1048576) return (n/1024).toFixed(1)+'KB';
  return (n/1048576).toFixed(1)+'MB';
}
async function fetchDownload(url, filename){
  try{
    const r = await fetch(url, {headers:{'X-API-Key': key}});
    if(!r.ok){
      let msg = String(r.status);
      try{ msg = (await r.json()).detail || msg; }catch(e){}
      alert('下载失败：'+msg); return;
    }
    const blob = await r.blob();
    const u = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = u; a.download = filename;
    document.body.appendChild(a); a.click(); a.remove();
    setTimeout(()=>URL.revokeObjectURL(u), 1500);
  }catch(e){ alert('下载出错：'+e); }
}
function downloadArtifact(sessionId, name){
  if(!sessionId) return;
  fetchDownload(BASE + '/v1/sessions/' + encodeURIComponent(sessionId)
    + '/artifacts/' + encodeURIComponent(name), name);
}
function downloadUploaded(fileId, name){
  fetchDownload(BASE + '/v1/files/' + encodeURIComponent(fileId) + '/download', name);
}
/* 会话内上传文件条：上传/打开会话后加载，点文件下载，× 删除 */
async function loadSessionFiles(sessionId){
  const bar = $('fileBar'); if(!bar) return;
  bar.innerHTML = '';
  if(!sessionId) return;
  let files = [];
  try{
    const r = await api('/v1/files?session_id=' + encodeURIComponent(sessionId));
    if(r.ok) files = (await r.json()).files || [];
  }catch(e){ return; }
  files.forEach(f=>{
    const chip = document.createElement('span');
    chip.className = 'filechip';
    chip.title = '点击下载 ' + f.filename;
    chip.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke-width="1.8" stroke-linecap="round">'
      + '<path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z"/><path d="M14 3v5h5"/></svg>'
      + '<span>' + esc(f.filename) + '</span><span class="fsize">' + fmtSize(f.size) + '</span>'
      + '<button class="fx" type="button" title="删除文件">×</button>';
    chip.onclick = (e)=>{ if(e.target.closest('.fx')) return; downloadUploaded(f.id, f.filename); };
    chip.querySelector('.fx').onclick = async (e)=>{
      e.stopPropagation();
      if(!confirm('删除文件「' + f.filename + '」？')) return;
      try{
        const rr = await api('/v1/files/' + encodeURIComponent(f.id), {method:'DELETE'});
        if(rr.ok) loadSessionFiles(sessionId);
      }catch(err){}
    };
    bar.appendChild(chip);
  });
}
/* 会话产物条：列出该会话磁盘上现存的生成产物（/v1/sessions/{id}/artifacts），
   点击下载，× 单独删除（立即释放存储配额；不影响本会话其他产物与上传文件）。 */
async function loadSessionArtifacts(sessionId){
  const bar = $('artifactBar'); if(!bar) return;
  bar.innerHTML = '';
  if(!sessionId) return;
  let arts = [];
  try{
    const r = await api('/v1/sessions/' + encodeURIComponent(sessionId) + '/artifacts');
    if(r.ok) arts = (await r.json()).artifacts || [];
  }catch(e){ return; }
  arts.forEach(a=>{
    const chip = document.createElement('span');
    chip.className = 'filechip';
    chip.title = '点击下载 ' + a.name;
    chip.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke-width="1.8" stroke-linecap="round">'
      + '<path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z"/><path d="M14 3v5h5"/></svg>'
      + '<span>' + esc(a.name) + '</span><span class="fsize">' + fmtSize(a.size) + '</span>'
      + '<button class="fx" type="button" title="删除产物">×</button>';
    chip.onclick = (e)=>{ if(e.target.closest('.fx')) return; downloadArtifact(sessionId, a.name); };
    chip.querySelector('.fx').onclick = async (e)=>{
      e.stopPropagation();
      if(!confirm('删除产物「' + a.name + '」？删除后不可再下载，并立即释放存储配额。')) return;
      try{
        const rr = await api('/v1/sessions/' + encodeURIComponent(sessionId)
          + '/artifacts/' + encodeURIComponent(a.name), {method:'DELETE'});
        if(rr.ok) loadSessionArtifacts(sessionId);
      }catch(err){}
    };
    bar.appendChild(chip);
  });
}
function renderArtifacts(w, list, beforeEl){
  if(!w || !list || !list.length) return;
  const box = document.createElement('div'); box.className='artifacts';
  list.forEach(a=>{
    const name = a && (a.name || a.filename);
    if(!name) return;
    if(a.deleted){
      // 产物已被删除：历史消息里的旧引用不再可点（后端删除时已标记 deleted=True）
      const dead = document.createElement('span');
      dead.className='artifact deleted';
      dead.title='该产物已删除';
      dead.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke-width="1.8" stroke-linecap="round">'
        + '<path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z"/><path d="M14 3v5h5"/></svg>'
        + '<span class="aname">'+esc(name)+'</span><span class="fsize">已删除</span>';
      box.appendChild(dead);
      return;
    }
    const btn = document.createElement('button');
    btn.type = 'button'; btn.className = 'artifact';
    btn.title = '点击下载 ' + name;
    btn.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke-width="1.8" stroke-linecap="round">'
      + '<path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z"/><path d="M14 3v5h5"/></svg>'
      + '<span class="aname">'+esc(name)+'</span>'
      + (a.size ? '<span class="fsize">'+fmtSize(a.size)+'</span>' : '');
    // 用全局 sid：历史消息渲染时 openSession 已把 sid 设成该会话
    btn.onclick = ()=>downloadArtifact(sid, name);
    box.appendChild(btn);
  });
  if(!box.children.length) return;
  if(beforeEl && beforeEl.parentNode === w) w.insertBefore(box, beforeEl);
  else w.appendChild(box);
}

/* 来源片段高亮：从提问里抽关键词（去停用词 + 长中文串切 2-gram），
   只做视觉强调，不改变片段内容；所有文本先 esc 再包 <mark>，防注入。 */
function escRe(s){ return String(s).replace(/[.*+?^${}()|[\]\\]/g, '\\$&'); }
function queryTerms(q){
  let s = String(q || '');
  const stop = ['请问','一下','有哪些','有什么','是什么','怎么样','怎么','如何','什么',
                '关于','可以','是否','知识库里','知识库','里的','哪些','吗','呢','的','了',
                '和','与','在','是','有','里','中','请','问','？','?','，',',','。','.','、'];
  stop.forEach(w => { s = s.split(w).join(' '); });
  const parts = s.split(/[\s\p{P}]+/u).map(x => x.trim()).filter(x => x.length >= 2);
  const terms = new Set();
  parts.forEach(p => {
    if(p.length <= 6) terms.add(p);
    if(p.length > 4){
      for(let i=0; i<p.length-1 && terms.size<8; i++) terms.add(p.slice(i, i+2));
    }
  });
  return [...terms].filter(t => t.length >= 2).sort((a,b) => b.length - a.length).slice(0, 10);
}
function highlightSnippet(text, q){
  const raw = String(text || '');
  const terms = queryTerms(q);
  if(!terms.length) return esc(raw);
  let out = esc(raw);
  try{
    const re = new RegExp('(' + terms.map(t => escRe(esc(t))).join('|') + ')', 'g');
    out = out.replace(re, '<mark>$1</mark>');
  }catch(e){}
  return out;
}
function prevQuery(w){
  const p = w && w.previousElementSibling;
  if(p && p.classList && p.classList.contains('me')) return p.dataset.content || '';
  const us = document.querySelectorAll('#log .msg.me');
  return us.length ? (us[us.length-1].dataset.content || '') : '';
}
function renderSources(w, meta_, beforeEl){
  const list = (meta_ && (meta_.sources || (meta_.evidence && meta_.evidence.sources))) || [];
  if(!w || !list.length) return;
  if(w.querySelector('.sources')) return;
  const box = document.createElement('details'); box.className='sources';
  const sum = document.createElement('summary');
  const inh = !!(meta_ && meta_.evidence && meta_.evidence.inherited);
  const q = prevQuery(w);
  sum.textContent = '参考来源（' + list.length + (inh ? ' · 沿用上一轮' : '') + '）';
  box.appendChild(sum);
  list.forEach((s, i)=>{
    const row = document.createElement('div'); row.className='srcrow';
    const head = document.createElement('div'); head.className='srchead';
    // 统一相关度口径：优先展示 dense_score（余弦 0~1），没有才退回通道原始 score，
    // 并用不同标签区分，避免 0.42 与 1.0 两种量纲混排被误读。
    const ds = (s.dense_score != null && !isNaN(Number(s.dense_score))) ? Number(s.dense_score) : null;
    const sc = (s.score != null && !isNaN(Number(s.score))) ? Number(s.score) : null;
    let scoreTxt = '', scoreTip = '';
    if(ds != null){ scoreTxt = '相关度 ' + ds.toFixed(2); scoreTip = '向量余弦相似度（0~1，越高越相关）'; }
    else if(sc != null){ scoreTxt = '检索分 ' + sc.toFixed(2); scoreTip = '检索通道原始分数（量纲依通道而定）'; }
    head.innerHTML = '<span>' + (i+1) + '. ' + esc(s.title || s.source || '未命名来源') + '</span>'
      + (scoreTxt ? '<span class="srcscore" title="' + scoreTip + '">' + scoreTxt + '</span>' : '');
    row.appendChild(head);
    if(s.source && s.title && s.title !== s.source){
      const sub = document.createElement('div'); sub.className='srcsub';
      sub.textContent = s.source; row.appendChild(sub);
    }
    if(s.snippet){
      const sn = document.createElement('div'); sn.className='srcsnippet';
      sn.innerHTML = highlightSnippet(s.snippet, q);
      row.appendChild(sn);
    }
    box.appendChild(row);
  });
  if(beforeEl && beforeEl.parentNode === w) w.insertBefore(box, beforeEl);
  else w.appendChild(box);
}
