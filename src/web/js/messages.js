/* 明辨前端 · messages.js —— 消息渲染（气泡 / 操作按钮 / 反馈 / 重新生成 / 标签与脱敏工具）与轻量安全 Markdown 渲染
   app.js 拆分模块 3/15（经典脚本，按 index_v2.html 中的脚本标签顺序加载，共享全局作用域）。
   无构建步骤：改完直接用 `node --check src/web/js/*.js src/web/app.js` 做语法校验。 */

/* ---------- 消息渲染 ---------- */
function paint(role, content, tier, meta_, messageId){
  const w = document.createElement('div');
  w.className = 'msg' + (role==='user'?' me':(role==='system'?' sys':''));
  if(messageId) w.dataset.mid = String(messageId);
  if(role==='user') w.dataset.content = content || '';
  if(role==='assistant' && tier) w.dataset.tier = tier;
  if(role!=='system'){
    const who = document.createElement('div'); who.className='who';
    who.textContent = role==='user' ? '我' : ('明辨' + (tier? ' · '+tierLabel(tier) : ''));
    w.appendChild(who);
  }
  const b = document.createElement('div'); b.className='bubble';
  if(role === 'assistant'){ b.classList.add('md'); b.innerHTML = renderMarkdown(content); }
  else { b.textContent = content; }
  w.appendChild(b);
  if(role==='assistant' && meta_ && meta_.artifacts && meta_.artifacts.length)
    renderArtifacts(w, meta_.artifacts);
  if(role==='assistant' && meta_) renderSources(w, meta_);
  if(meta_ && meta_.decision){
    const m=document.createElement('div'); m.className='meta';
    const src = meta_.decision.source;
    m.innerHTML = '<span class="tag">'+tierLabel(tier)+'</span>'
      + '<span class="tag">'+srcLabel(src)+'</span>'
      + '<span class="tag">'+(meta_.elapsed_sec||0)+'s</span>'
      + obsTags(meta_)
      + (meta_.search_used? '<span class="tag">检索 '+meta_.search_used+' 次</span>':'')
      + (meta_.tools_used&&meta_.tools_used.length? '<span class="tag">工具: '+meta_.tools_used.join(' / ')+'</span>':'')
      + (meta_.degradation? '<span class="tag bad" title="'+esc(meta_.degradation)+'">降级: '+esc(degradationLabel(meta_.degradation))+'</span>':'');
    w.appendChild(m);
  }
  $('log').appendChild(w);
  if(role==='user' && messageId) attachUserActions(w, messageId, content);
  if(role==='assistant' && messageId) addFeedbackUI(w, messageId, content);
  $('log').scrollTop = $('log').scrollHeight;
  return w;
}
/* 用户消息操作：编辑重问（后端用 edit_of 更新该条 user 消息并截断后续轮次） */
function attachUserActions(w, messageId, content){
  if(!w || !messageId || w.querySelector('.fb')) return;
  const box = document.createElement('div'); box.className='fb';
  const ed = document.createElement('button');
  ed.className='fb-btn'; ed.type='button'; ed.textContent='编辑';
  ed.onclick = ()=>{
    if(sending || w.querySelector('.editbox')) return;
    const b = w.querySelector('.bubble'); if(!b) return;
    const cur = w.dataset.content || content || '';
    b.style.display = 'none';
    const wrap = document.createElement('div'); wrap.className = 'editbox';
    const ta = document.createElement('textarea');
    ta.value = cur;
    ta.style.cssText = 'width:100%;min-height:72px;border:1px solid var(--line);border-radius:8px;'
      + 'padding:8px;font:inherit;resize:vertical;background:#fff;color:var(--text)';
    const row = document.createElement('div');
    row.style.cssText = 'display:flex;gap:8px;margin-top:6px';
    const save = document.createElement('button');
    save.className='fb-btn fb-retry'; save.type='button'; save.textContent='保存并重问';
    const cancel = document.createElement('button');
    cancel.className='fb-btn'; cancel.type='button'; cancel.textContent='取消';
    cancel.onclick = ()=>{ wrap.remove(); b.style.display=''; };
    save.onclick = ()=>{
      if(sending) return;
      const nv = ta.value.trim();
      if(!nv){ ta.focus(); return; }
      // 后端会删除该 user 消息之后的全部消息，前端同步清掉后续气泡
      let n = w.nextElementSibling;
      while(n){ const nx = n.nextElementSibling; n.remove(); n = nx; }
      w.dataset.content = nv;
      b.textContent = nv; b.style.display = '';
      wrap.remove();
      send(nv, {mid: messageId, edit: true});
    };
    row.appendChild(save); row.appendChild(cancel);
    wrap.appendChild(ta); wrap.appendChild(row);
    w.appendChild(wrap);
    ta.focus();
  };
  box.appendChild(ed);
  w.appendChild(box);
}
/* 流式首事件才拿到 user 消息 id：补写到对应 user 气泡，供编辑/重新生成定位 */
function setUserMessage(w, mid, content, tier){
  if(!w || !mid) return;
  w.dataset.mid = String(mid);
  if(content !== undefined) w.dataset.content = content || '';
  attachUserActions(w, String(mid), content || w.dataset.content || '');
}
/* 在线反馈：对 assistant 消息点 👍/👎 → POST /v1/messages/{id}/feedback（幂等 upsert） */
function addFeedbackUI(w, messageId, content){
  if(!messageId || w.querySelector('.fb')) return;
  const box = document.createElement('div'); box.className='fb';
  // 复制回答
  const cp = document.createElement('button');
  cp.className='fb-btn'; cp.type='button'; cp.textContent='复制';
  cp.onclick = async ()=>{
    const text = content || '';
    try{
      if(navigator.clipboard && navigator.clipboard.writeText) await navigator.clipboard.writeText(text);
      else { const ta=document.createElement('textarea'); ta.value=text; document.body.appendChild(ta);
             ta.select(); document.execCommand('copy'); ta.remove(); }
      cp.textContent='已复制'; setTimeout(()=>cp.textContent='复制', 1200);
    }catch(e){ cp.textContent='复制失败'; setTimeout(()=>cp.textContent='复制', 1200); }
  };
  box.appendChild(cp);
  // 重新生成：对该回答对应的上一条 user 消息重跑（不重复落用户消息）
  const rg = document.createElement('button');
  rg.className='fb-btn'; rg.type='button'; rg.textContent='重新生成';
  rg.onclick = ()=>regenerateFrom(w);
  box.appendChild(rg);
  const mk = (rating, label) => {
    const btn = document.createElement('button');
    btn.className='fb-btn'; btn.type='button'; btn.textContent=label;
    btn.onclick = async () => {
      btn.disabled = true;
      try{
        const r = await api('/v1/messages/'+messageId+'/feedback',
          {method:'POST', body:JSON.stringify({rating:rating})});
        if(r.ok){
          box.innerHTML = '<span class="fb-done">'+(rating>0?'👍 已标记有用':'👎 已标记没用')+'</span>';
        }else{
          btn.textContent = '反馈失败'; btn.disabled = false;
        }
      }catch(e){ btn.textContent = '网络错误'; btn.disabled = false; }
    };
    return btn;
  };
  box.appendChild(mk(1,'👍 有用'));
  box.appendChild(mk(-1,'👎 没用'));
  w.appendChild(box);
}
/* 重新生成：复用上一条 user 消息，清掉旧回答及其后的轮次后重跑 */
function regenerateFrom(w){
  if(sending || !w) return;
  const prev = w.previousElementSibling;
  if(!prev || !prev.classList.contains('me')) return;
  const mid = prev.dataset.mid;
  if(!mid) return;
  if(w.nextElementSibling && !confirm('重新生成会删除该问题之后的对话，继续？')) return;
  const q = prev.dataset.content || '';
  if(!q) return;
  const keepTier = w.dataset.tier || '';
  let n = prev.nextElementSibling;
  while(n){ const nx = n.nextElementSibling; n.remove(); n = nx; }
  send(q, {mid: mid, edit: false, tier: keepTier});
}
function tierLabel(t){
  const x = (tiers||[]).find(y=>y.id===t);
  return x? x.label : (t||'');
}
function degradationLabel(code){
  const m = {
    llm_unavailable: '模型服务暂不可用',
    llm_fallback_vendor: '已切换备用模型',
    rag_no_evidence: '知识库证据不足',
    rag_no_retrieval: '未触发知识库检索',
    citation_unverified: '部分引用无法溯源',
    client_aborted: '已中断',
    agent_error: '生成失败',
  };
  return m[code] || code;
}
/* 轻量运行摘要：首字延迟 / 预检索耗时 / 模型轮次 / 来源条数（企业用户要知道慢在哪、从哪来） */
function obsTags(meta_){
  const m = meta_ || {};
  const t = m.timing || {}, s = m.run_stats || {};
  let h = '';
  if(s.model_rounds) h += '<span class="tag" title="本轮模型调用轮次">模型 '+s.model_rounds+' 轮</span>';
  if(t.first_token_ms) h += '<span class="tag" title="首字延迟">首字 '+(t.first_token_ms/1000).toFixed(1)+'s</span>';
  if(t.prefetch_ms) h += '<span class="tag" title="知识库预检索耗时">预检索 '+(t.prefetch_ms/1000).toFixed(1)+'s</span>';
  if(s.sources) h += '<span class="tag" title="参考来源条数">来源 '+s.sources+' 条</span>';
  if(s.tool_calls && !(m.tools_used && m.tools_used.length))
    h += '<span class="tag" title="工具调用次数">工具 '+s.tool_calls+' 次</span>';
  return h;
}
function srcLabel(src){
  return src==='manual' ? '手动指定'
       : src==='session' ? '会话偏好'
       : src==='intent' ? '自动识别'
       : '模型判断';
}
// 转义 HTML，防止子任务清单 / 用户输入里的 < > & 破坏 DOM 或注入
function esc(s){
  return String(s==null?'':s)
    .replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;')
    .replace(/"/g,'&quot;').replace(/'/g,'&#39;');
}

/* ---------- 轻量安全 Markdown 渲染（先转义再格式化，链接只允许 http/https） ---------- */
function renderMarkdown(src){
  let text = String(src==null ? '' : src).replace(/\r\n?/g, '\n');
  const blocks = [];
  text = text.replace(/```[^\n`]*\n([\s\S]*?)```/g, (m, code)=>{
    blocks.push('<pre><code>' + esc(code) + '</code></pre>');
    return '\u0000B' + (blocks.length - 1) + '\u0000';
  });
  const inline = (t)=> esc(t)
    .replace(/`([^`]+)`/g, '<code>$1</code>')
    .replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>')
    .replace(/(^|[^*])\*([^*\n]+)\*/g, '$1<em>$2</em>')
    .replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g,
             '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>');
  const lines = text.split('\n');
  const out = [];
  let listType = '';
  const closeList = ()=>{ if(listType){ out.push(listType==='ul'?'</ul>':'</ol>'); listType=''; } };
  const isTableSep = (ln)=> /^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)+\|?\s*$/.test(ln);
  const splitRow = (ln)=> ln.trim().replace(/^\|/, '').replace(/\|$/, '').split('|').map(x=>x.trim());
  for(let i=0; i<lines.length; i++){
    const line = lines[i];
    const bm = line.match(/^\u0000B(\d+)\u0000$/);
    if(bm){ closeList(); out.push(blocks[+bm[1]] || ''); continue; }
    if(!line.trim()){ closeList(); continue; }
    // table
    if(line.includes('|') && i+1 < lines.length && isTableSep(lines[i+1])){
      closeList();
      const head = splitRow(line);
      let html = '<table><thead><tr>' + head.map(c=>'<th>'+inline(c)+'</th>').join('') + '</tr></thead><tbody>';
      i += 2;
      while(i < lines.length && lines[i].includes('|') && lines[i].trim()){
        const cells = splitRow(lines[i]);
        html += '<tr>' + cells.map(c=>'<td>'+inline(c)+'</td>').join('') + '</tr>';
        i++;
      }
      i--;
      out.push(html + '</tbody></table>');
      continue;
    }
    let m = line.match(/^(#{1,3})\s+(.*)$/);
    if(m){ closeList(); const lv=m[1].length; out.push('<h'+lv+'>'+inline(m[2])+'</h'+lv+'>'); continue; }
    m = line.match(/^\s*[-*]\s+(.*)$/);
    if(m){ if(listType!=='ul'){ closeList(); out.push('<ul>'); listType='ul'; } out.push('<li>'+inline(m[1])+'</li>'); continue; }
    m = line.match(/^\s*\d+[.)]\s+(.*)$/);
    if(m){ if(listType!=='ol'){ closeList(); out.push('<ol>'); listType='ol'; } out.push('<li>'+inline(m[1])+'</li>'); continue; }
    m = line.match(/^\s*>\s?(.*)$/);
    if(m){ closeList(); out.push('<blockquote>'+inline(m[1])+'</blockquote>'); continue; }
    closeList();
    out.push('<p>'+inline(line)+'</p>');
  }
  closeList();
  return out.join('\n');
}
