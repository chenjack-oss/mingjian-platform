/* 明辨前端 · chat.js —— 流式输出（SSE 打字机 / 阶段状态 / 停止）与发送编排（send / ensureSession）
   app.js 拆分模块 5/15（经典脚本，按 index_v2.html 中的脚本标签顺序加载，共享全局作用域）。
   无构建步骤：改完直接用 `node --check src/web/js/*.js src/web/app.js` 做语法校验。 */

/* ---------- 流式输出（打字机）----------
   后端 POST /v1/sessions/{id}/messages/stream 返回 SSE：
       event: start / token / tool / done / error
   用 fetch + ReadableStream 手工解帧 —— EventSource 只支持 GET，
   而提问内容可能很长（上限 20000 字），塞不进 query string。

   三个容易做错的细节：
     1. token 是**增量**，直接 append 到 textContent。用新文本整体替换会让
        已渲染内容闪一下，长答案下还会明显卡。
     2. 首字可能要等很久（rag 档要先跑 kb_search，实测 20~40s）。
        这段时间必须显示"正在调用 kb_search…"，否则用户看到的就是白屏。
     3. 解帧要留尾巴：一次 read() 可能切在帧中间，必须把最后一行留在 buffer 里
        等下一块补齐，否则会随机丢事件。 */
function statusLine(h, t0, stage){
  const secs = ((Date.now() - t0) / 1000).toFixed(1);
  h.st.innerHTML = '<span class="tag">' + esc(stage || '正在处理') + ' · ' + secs + 's</span>';
}
function paintStream(tier){
  const w = document.createElement('div'); w.className='msg';
  const who = document.createElement('div'); who.className='who';
  who.textContent = '明辨' + (tier ? ' · '+tierLabel(tier) : '');
  w.appendChild(who);
  const b = document.createElement('div'); b.className='bubble'; b.textContent='';
  const st = document.createElement('div'); st.className='meta';
  st.innerHTML = '<span class="tag">思考中…</span>';
  w.appendChild(b); w.appendChild(st);
  const stick = nearBottom();
  $('log').appendChild(w);
  scrollIfStick(stick);
  return {w, b, st};
}

async function streamSend(s, body, tier, signal, userW){
  const h = paintStream(tier);
  const prevUser = userW || ((h.w.previousElementSibling && h.w.previousElementSibling.classList.contains('me'))
                             ? h.w.previousElementSibling : null);
  const replay = body.edit_of ? {mid: body.edit_of, edit: true, tier: tier}
               : (body.regenerate_of ? {mid: body.regenerate_of, edit: false, tier: tier} : null);
  const t0 = Date.now();
  let full = '', done = null, stage = '', streamErr = '', taskEvt = null;
  const update = ()=> statusLine(h, t0, stage || '思考中');
  update();
  const timer = setInterval(update, 500);   // 即使服务端还没推事件，本地计时也在走
  try{
    const r = await fetch(BASE + '/v1/sessions/'+s+'/messages/stream', {
      method:'POST',
      headers: {'X-API-Key': key, 'Content-Type':'application/json'},
      body: JSON.stringify(body),
      signal,
    });
    if(!r.ok){
      if(r.status===429){
        const wait = parseInt(r.headers.get('Retry-After')||'1',10);
        h.b.textContent = '请求太频繁了，请 '+wait+' 秒后再试';
        h.st.innerHTML = '<span class="tag bad">请求过于频繁</span>';
        await sleep(wait*1000);
      }else{
        let msg = String(r.status);
        try{ const d = await r.json(); msg = d.detail || msg; }catch(e){}
        h.b.textContent = '请求失败：'+msg;
        h.st.innerHTML = '<span class="tag bad">'+r.status+'</span>';
        addRetryUI(h.w, body.content, replay);
      }
      return;
    }
    const reader = r.body.getReader();
    const dec = new TextDecoder('utf-8');
    let buf = '', ev = null;
    for(;;){
      const {value, done:fin} = await reader.read();
      if(fin) break;
      buf += dec.decode(value, {stream:true});
      const lines = buf.split('\n');
      buf = lines.pop();                      // 可能是不完整的一行，留给下一块
      for(const ln0 of lines){
        const ln = ln0.replace(/\r$/,'');
        if(ln.startsWith('event: ')){ ev = ln.slice(7); continue; }
        if(!ln.startsWith('data: ') || !ev) continue;
        let d; try{ d = JSON.parse(ln.slice(6)); }catch(e){ ev=null; continue; }
        if(ev==='start'){
          if(d.user_message_id) setUserMessage(prevUser, d.user_message_id, body.content, d.tier);
        }else if(ev==='token'){
          const stick = nearBottom();
          full += d.text || '';
          h.b.textContent = full;
          scrollIfStick(stick);
        }else if(ev==='tool'){
          stage = toolLabel(d.name);
          update();
        }else if(ev==='progress'){
          if(d.elapsed != null) statusLine(h, Date.now() - d.elapsed*1000, stage || '处理中');
        }else if(ev==='done'){
          done = d;
        }else if(ev==='task'){
          taskEvt = d;
        }else if(ev==='error'){
          streamErr = d.error || '生成出错';
          if(!full) h.st.innerHTML = '<span class="tag bad">'+esc(streamErr)+'</span>';
        }
        ev = null;
      }
    }
  }catch(e){
    if(e && e.name === 'AbortError'){
      if(!full) h.b.textContent = '（已停止生成）';
      h.st.innerHTML = '<span class="tag">已停止生成</span>';
      return;
    }
    h.b.textContent = full || ('网络错误：'+e);
    h.st.innerHTML = '<span class="tag bad">连接中断</span>';
    addRetryUI(h.w, body.content, replay);
    return;
  }finally{
    clearInterval(timer);
  }
  if(taskEvt && taskEvt.task){
    // 服务端把长任务（深度调研）转异步了：移除流式占位，交给轮询 UI（有进度/取消/重试）
    try{ h.w.remove(); }catch(e){}
    await trackTask(taskEvt.task, prevUser, body.content);
    return;
  }
  if(!done){
    if(!full) h.b.textContent = streamErr ? ('生成失败：'+streamErr) : '流未正常结束';
    if(!streamErr) h.st.innerHTML = '<span class="tag bad">流未正常结束</span>';
    addRetryUI(h.w, body.content, replay);
    return;
  }
  if(!full) h.b.textContent = done.content || '';
  const finalText = full || done.content || '';
  if(finalText){ h.b.classList.add('md'); h.b.innerHTML = renderMarkdown(finalText); }
  const meta_ = done.meta || {};
  renderArtifacts(h.w, done.artifacts || meta_.artifacts || [], h.st);
  if(sid && typeof loadSessionArtifacts === 'function') loadSessionArtifacts(sid);
  renderSources(h.w, meta_, h.st);
  const src = meta_.decision && meta_.decision.source;
  h.st.innerHTML =
      '<span class="tag">'+tierLabel(done.tier||tier)+'</span>'
    + '<span class="tag">'+srcLabel(src)+'</span>'
    + '<span class="tag">'+((meta_.elapsed_sec!=null? meta_.elapsed_sec : (Date.now()-t0)/1000)).toFixed(1)+'s</span>'
    + obsTags(meta_)
    + (meta_.search_used? '<span class="tag">检索 '+meta_.search_used+' 次</span>':'')
    + ((done.tools_used&&done.tools_used.length)? '<span class="tag">工具: '+done.tools_used.join(' / ')+'</span>':'')
    + (meta_.cached? '<span class="tag">缓存命中</span>':'')
    + (meta_.degradation? '<span class="tag bad" title="'+esc(meta_.degradation)+'">降级: '+esc(degradationLabel(meta_.degradation))+'</span>':'');
  if(done.user_message_id) setUserMessage(prevUser, done.user_message_id, body.content, done.tier);
  if(done.tier) h.w.dataset.tier = done.tier;
  if(streamErr) addRetryUI(h.w, body.content, replay);
  addFeedbackUI(h.w, done.message_id, finalText);
}

/* ---------- 发送 ---------- */
async function ensureSession(){
  if(sid) return sid;
  const r = await api('/v1/sessions', {method:'POST', body:JSON.stringify({title:'新对话'})});
  if(!r.ok) return null;
  const s = (await r.json()).session;
  sid = s.id; $('title').textContent = s.title || '新对话';
  refreshList();
  return sid;
}

async function send(text, replay){
  if(sending) return;                       // 防重入：回答中按 Enter 不会再发一条
  const input = activeInput();
  const v = (text!==undefined? text : input.value).trim();
  if(!v) return;
  if(!replay) input.value='';
  sending = true;
  const tier = (replay && replay.tier) ? replay.tier : curTier;
  canStop = tier !== 'research';   // 流式才可停止；research 走异步任务有独立取消
  setBusy(true);
  enterChatView();
  let userW = null;
  if(!replay){
    if(!sid) $('title').textContent = v.slice(0,20) || '新对话';
    userW = paint('user', v, '', null);
  }else{
    // 重新生成/编辑重问复用已有 user 气泡（编辑时已就地更新文本）
    const us = $('log').querySelectorAll('.msg.me');
    userW = us.length ? us[us.length-1] : null;
  }
  curAbort = new AbortController();
  try{
    const s = await ensureSession();
    if(!s){ paint('assistant','会话创建失败，请重试','',null); return; }
    const effort = effortSupported(curModel) ? curEffort : '';
    const body = {content:v};
    if(replay){
      if(replay.edit) body.edit_of = Number(replay.mid);
      else body.regenerate_of = Number(replay.mid);
    }
    if(tier !== 'auto') body.tier = tier;
    if(effort) body.effort = effort;
    if(curModel && curModel !== 'auto') body.model = curModel;
    try{
      if(tier !== 'research'){
        canStop = true;
        await streamSend(s, body, tier, curAbort.signal, userW);
      }else{
        const r = await api('/v1/sessions/'+s+'/messages',
                            {method:'POST', body:JSON.stringify(body), signal:curAbort.signal});
        const d = await r.json();
        if(!r.ok){
          if(r.status===429){
            const wait = parseInt(r.headers.get('Retry-After')||'1',10);
            paint('assistant','请求太频繁了，请 '+wait+' 秒后再试','',null);
            await sleep(wait*1000);
          }else{
            paint('assistant','请求失败：'+(d.detail||r.status),'',null);
          }
        }else if(d.task && d.result){
          if(userW && d.result.user_message_id) setUserMessage(userW, d.result.user_message_id, v, d.result.tier);
          paint('assistant', d.result.content, d.result.tier, d.result.meta, d.result.message_id);
        }else if(d.task){
          await trackTask(d.task, userW, v);
        }else{
          if(userW && d.user_message_id) setUserMessage(userW, d.user_message_id, v, d.tier);
          paint('assistant', d.content, d.tier, d.meta, d.message_id);
        }
      }
      if(!replay) $('title').textContent = v.slice(0,20) || '新对话';
      refreshList();
    }catch(e){
      if(e && e.name === 'AbortError') paint('system','已停止请求','',null);
      else paint('assistant','网络错误：'+e,'',null);
    }
  }finally{
    sending = false; canStop = false; curAbort = null;
    setBusy(false);
    activeInput().focus();
  }
}

const sleep = ms => new Promise(r=>setTimeout(r,ms));
