/* 明辨前端 · tasks.js —— 异步任务轮询与状态卡（trackTask / 导出会话 Markdown / 中断确认 / 停止与忙碌态）
   app.js 拆分模块 6/15（经典脚本，按 index_v2.html 中的脚本标签顺序加载，共享全局作用域）。
   无构建步骤：改完直接用 `node --check src/web/js/*.js src/web/app.js` 做语法校验。 */

/* ---------- 异步任务轮询（P3）----------
   为什么要单独一段逻辑：research 档实测 40~50 秒，HTTP 同步等必然超时。
   服务端返回 202 + task_id 后，前端每 2 秒查一次状态，把 pending/running
   **如实显示出来** —— 转圈但没有任何反馈，用户会以为卡死了。 */
function statusText(st, sec){
  const s = Math.round(sec);
  switch(st){
    case 'pending':  return '任务已受理，等待 worker 取走…（'+s+'s）';
    case 'running':  return '正在执行…（'+s+'s）';
    case 'success':  return '完成（'+s+'s）';
    case 'failure':  return '任务失败（'+s+'s）';
    case 'revoked':  return '已取消（'+s+'s）';
    case 'stalled':  return '任务中断：worker 心跳断了（'+s+'s）—— 可以点重试';
    case 'interrupted': return '规划完成，等待你确认执行（'+s+'s）';
    default:         return st+'（'+s+'s）';
  }
}

/* 会话导出为 Markdown：包含提问/回答正文、助手档位、参考来源（含相关度）与生成文件名 */
function buildSessionMarkdown(data, fallbackTitle){
  const sess = (data && data.session) || {};
  const msgs = (data && data.messages) || [];
  const title = sess.title || fallbackTitle || '明辨会话';
  const out = [];
  out.push('# ' + title, '');
  out.push('> 导出自明辨平台 · ' + new Date().toLocaleString('zh-CN')
           + ' · 共 ' + msgs.length + ' 条消息', '');
  msgs.forEach(m=>{
    const role = m.role === 'user' ? '我' : (m.role === 'assistant' ? '明辨' : '系统');
    const meta = m.meta || {};
    let head = '## ' + role;
    if(m.role === 'assistant' && m.tier) head += '（' + tierLabel(m.tier) + '）';
    out.push(head, '');
    out.push((m.content || '').trim(), '');
    if(m.role === 'assistant'){
      const srcs = meta.sources || (meta.evidence && meta.evidence.sources) || [];
      if(srcs.length){
        out.push('**参考来源（' + srcs.length + '）**', '');
        srcs.forEach((s, i)=>{
          let line = (i + 1) + '. ' + (s.title || s.source || '未命名来源');
          if(s.source && s.title && s.title !== s.source) line += '（' + s.source + '）';
          if(s.dense_score != null && !isNaN(Number(s.dense_score)))
            line += ' · 相关度 ' + Number(s.dense_score).toFixed(2);
          out.push(line);
        });
        out.push('');
      }
      const arts = meta.artifacts || [];
      if(arts.length){
        const names = arts.map(a=>a && (a.name || a.filename)).filter(Boolean);
        if(names.length) out.push('**生成文件**：' + names.join('、'), '');
      }
    }
  });
  return out.join('\n');
}
async function exportSession(){
  if(!sid){ paint('system', '当前没有可导出的会话', '', null); return; }
  const r = await api('/v1/sessions/' + sid);
  if(!r.ok){ paint('system', '导出失败：HTTP ' + r.status, '', null); return; }
  const d = await r.json();
  const title = ($('title') && $('title').textContent) || (d.session && d.session.title) || '明辨会话';
  const md = buildSessionMarkdown(d, title);
  const safe = String(title).replace(/[\\/:*?"<>|\s]+/g, '_').slice(0, 40) || 'session';
  const stamp = new Date().toISOString().slice(0, 10).replace(/-/g, '');
  downloadText('明辨_' + safe + '_' + stamp + '.md', md);
}

/* 服务端时间可能是 naive UTC（无时区标记），浏览器会误当本地时间导致心跳差 8 小时 */
function parseServerTime(s){
  if(!s) return null;
  let x = String(s);
  if(!/[zZ]|[+-]\d\d:?\d\d$/.test(x)) x += 'Z';
  const t = Date.parse(x);
  return isNaN(t) ? null : t;
}
function downloadText(name, text){
  const blob = new Blob([text || ''], {type:'text/markdown;charset=utf-8'});
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url; a.download = name;
  document.body.appendChild(a); a.click();
  setTimeout(()=>{ a.remove(); URL.revokeObjectURL(url); }, 500);
}
async function trackTask(task, userW, userText){
  const tid = task.id, t0 = Date.now();
  let cur = task.status;

  // 占位消息：先显示状态，任务完成后把内容替换掉
  const w = document.createElement('div'); w.className='msg';
  const who = document.createElement('div'); who.className='who'; who.textContent='明辨 · 任务';
  const b = document.createElement('div'); b.className='bubble';
  const bar = document.createElement('div'); bar.className='taskbar';
  bar.innerHTML = '<i></i>';
  const m = document.createElement('div'); m.className='meta';
  w.appendChild(who); w.appendChild(b); w.appendChild(bar); w.appendChild(m);
  b.textContent = statusText(cur, 0);
  m.innerHTML = '<span class="tag">'+esc(task.tier)+'</span><span class="tag">'+esc(tid)+'</span>';
  const acts = document.createElement('div'); acts.className='meta';
  w.appendChild(acts);
  $('log').appendChild(w); $('log').scrollTop = $('log').scrollHeight;

  const stopBtn = document.createElement('button');
  stopBtn.className='act'; stopBtn.textContent='取消';
  stopBtn.onclick = async ()=>{
    stopBtn.disabled = true; stopBtn.textContent='取消中…';
    const r = await api('/v1/tasks/'+tid, {method:'DELETE'});
    if(!r.ok){ stopBtn.disabled=false; stopBtn.textContent='取消'; }
  };
  acts.appendChild(stopBtn);

  let lastTask = null;
  while(true){
    await sleep(2000);
    const r = await api('/v1/tasks/'+tid);
    if(!r.ok){
      bar.remove();
      b.textContent='查询任务状态失败（HTTP '+r.status+'）';
      return;
    }
    const d = (await r.json()).task;
    lastTask = d;
    cur = d.status;
    b.textContent = statusText(cur, (Date.now()-t0)/1000);
    // 心跳：后端 worker 每 task_heartbeat_sec 写一次 updated_at，真实反映"还活着"
    const hb = parseServerTime(d.updated_at);
    if(cur === 'running' || cur === 'pending'){
      const beatAge = hb ? Math.max(0, Math.round((Date.now()-hb)/1000)) : null;
      m.innerHTML = '<span class="tag">'+esc(task.tier)+'</span><span class="tag">'+esc(tid)+'</span>'
        + (beatAge != null ? '<span class="tag" title="worker 最近一次心跳距今">心跳 '+beatAge+'s 前</span>' : '');
    }
    const stick = nearBottom();
    scrollIfStick(stick);
    if(['success','failure','revoked','stalled','interrupted'].indexOf(cur) >= 0) break;
  }
  bar.remove();
  acts.innerHTML='';

  // P-3：interrupted = 规划完成、等人工确认。渲染规划清单 + 确认/修改交互，
  // 而不是像失败那样只给个重试。这是"任务级 interrupt/resume"的前端出口。
  if(cur === 'interrupted'){
    b.textContent = '规划完成，请确认后我再开始执行：';
    const d = (await (await api('/v1/tasks/'+tid)).json()).task;
    const intr = d.interrupt || {};
    const plan = intr.plan || [];
    const list = document.createElement('div');
    list.style.cssText = 'margin:8px 0 4px;padding-left:18px;font-size:13px;line-height:1.9';
    list.innerHTML = plan.length
      ? plan.map((p,i)=>'<div>'+ (i+1) +'. '+esc(p)+'</div>').join('')
      : '<div style="color:#8a8f99">（无子任务清单）</div>';
    w.appendChild(list);

    const okBtn = document.createElement('button');
    okBtn.className='act'; okBtn.textContent='确认执行';
    okBtn.onclick = async ()=>{
      okBtn.disabled = true; okBtn.textContent='提交中…';
      const rr = await api('/v1/tasks/'+tid+'/resume',
        {method:'POST', body:JSON.stringify({confirmed:true, plan:plan})});
      if(rr.ok){
        w.remove();
        const nt = (await rr.json()).task;
        if(nt && nt.status === 'success'){
          paint('assistant', (nt.result||{}).content||'', nt.tier, (nt.result||{}).meta);
        }else{
          await trackTask({id:tid, tier:task.tier});
        }
      }else{
        okBtn.disabled=false; okBtn.textContent='确认执行';
        let msg='提交失败'; try{ msg=(await rr.json()).detail||msg; }catch(e){}
        b.textContent='确认失败：'+msg;
      }
    };
    acts.appendChild(okBtn);

    const editBtn = document.createElement('button');
    editBtn.className='act'; editBtn.textContent='修改规划';
    editBtn.onclick = ()=>{
      const txt = document.createElement('textarea');
      txt.value = plan.join('\n');
      txt.style.cssText = 'width:100%;min-height:90px;border:1px solid var(--line);'
        +'border-radius:8px;padding:8px;font:inherit;margin:6px 0;resize:vertical';
      list.innerHTML=''; list.appendChild(txt);
      const save = document.createElement('button');
      save.className='act'; save.textContent='按此修改确认';
      save.onclick = async ()=>{
        const newPlan = txt.value.split('\n').map(x=>x.trim()).filter(Boolean);
        save.disabled = true;
        const rr = await api('/v1/tasks/'+tid+'/resume',
          {method:'POST', body:JSON.stringify({confirmed:true, plan:newPlan})});
        if(rr.ok){ w.remove(); await trackTask({id:tid, tier:task.tier}); }
        else{ save.disabled=false; save.textContent='按此修改确认'; }
      };
      list.appendChild(save);
      editBtn.style.display='none';
    };
    acts.appendChild(editBtn);
    return;
  }

  if(cur === 'success'){
    const d = (await (await api('/v1/tasks/'+tid)).json()).task;
    const res = d.result || {};
    if(userW && res.user_message_id) setUserMessage(userW, res.user_message_id, userText, res.tier);
    // 调研报告/任务结果是 Markdown（标题、列表、链接），必须走安全渲染，
    // 否则用户看到的是一堆 # 和 ** 原文（与普通消息的阅读体验不一致）。
    b.className = 'bubble md';
    b.innerHTML = renderMarkdown(res.content || '（任务成功但没有返回内容）');
    renderArtifacts(w, res.artifacts || (res.meta && res.meta.artifacts) || [], acts);
    renderSources(w, res.meta || {}, acts);
    // 结果一键下载为 .md（即使本轮没调 write_document 落盘，也能把报告带走）
    const dl = document.createElement('button');
    dl.className='act'; dl.type='button'; dl.textContent='下载报告 (.md)';
    dl.onclick = ()=>{
      const stamp = new Date().toISOString().slice(0,10).replace(/-/g,'');
      const safeTid = String(tid).replace(/[^A-Za-z0-9_-]/g, '');
      downloadText('调研报告_' + (safeTid || stamp) + '.md', res.content || '');
    };
    acts.appendChild(dl);
    if(res.meta){
      const mt = res.meta;
      m.innerHTML = '<span class="tag">'+res.tier+'</span>'
        + '<span class="tag">'+(mt.elapsed_sec||0)+'s</span>'
        + obsTags(mt)
        + (mt.search_used? '<span class="tag">检索 '+mt.search_used+' 次</span>':'')
        + (mt.tools_used&&mt.tools_used.length? '<span class="tag">工具: '+mt.tools_used.join(' / ')+'</span>':'')
        + (mt.degradation? '<span class="tag bad" title="'+esc(mt.degradation)+'">降级: '+esc(degradationLabel(mt.degradation))+'</span>':'');
    }
    addFeedbackUI(w, res.message_id, res.content || '');
    return;
  }

  // 未成功：给一个重试出口。
  // 存在理由（实测）：worker 整个容器没了的时候，Celery 不会把消息从 unacked 放回来，
  // 只能靠应用层重试。按钮不是装饰，是那个兜底。
  const d = (await (await api('/v1/tasks/'+tid)).json()).task;
  if(d.error){
    // 失败/取消/中断说明：文本用 textContent 写入（错误里可能带回显的用户输入/HTML）
    const label = cur === 'revoked' ? '取消说明' : (cur === 'stalled' ? '中断说明' : '失败原因');
    const e = document.createElement('div'); e.className='meta';
    e.innerHTML = '<span class="tag bad">'+label+'</span>';
    const det = document.createElement('div'); det.className='meta taskerr';
    det.style.color = 'var(--muted)';
    det.textContent = d.error;
    w.appendChild(e); w.appendChild(det);
  }
  if(cur === 'stalled'){
    // 崩溃恢复：stalled 优先给「从断点继续」（真续跑，从 checkpoint 接着跑），
    // 兜底给「重试」（重跑，从头再来）。续跑比重跑省 token、不重复已完成的工具调用，
    // 所以按钮顺序上续跑在前。
    const rbtn = document.createElement('button'); rbtn.className='act'; rbtn.textContent='从断点继续';
    rbtn.onclick = async ()=>{
      rbtn.disabled = true; rbtn.textContent='续跑中…';
      // 后端会先探测能不能续（/v1/resume/tasks 未 confirm 时返回 state+risk），
      // 这里直接 confirm=true 触发；若不可续，后端返回 409 带 reason。
      const rr = await api('/v1/resume/tasks/'+tid,
        {method:'POST', body:JSON.stringify({confirm:true})});
      if(rr.ok){
        w.remove();
        await trackTask({id:tid, tier:task.tier});
      }else{
        rbtn.disabled=false; rbtn.textContent='从断点继续';
        let msg='续跑失败'; try{ msg=(await rr.json()).reason||(await rr.json()).detail||msg; }catch(e){}
        const hint = document.createElement('div'); hint.className='meta';
        hint.innerHTML = '<span class="tag bad">'+esc(msg)+'</span>';
        w.appendChild(hint);
      }
    };
    acts.appendChild(rbtn);
  }
  if(cur === 'stalled' || cur === 'failure'){
    const rb = document.createElement('button'); rb.className='act'; rb.textContent='重试';
    rb.onclick = async ()=>{
      rb.disabled = true; rb.textContent='重试中…';
      const rr = await api('/v1/tasks/'+tid+'/retry', {method:'POST', body:'{}'});
      if(rr.ok){
        w.remove();
        await trackTask({id:tid, tier:task.tier});
      }else{
        rb.disabled=false; rb.textContent='重试';
      }
    };
    acts.appendChild(rb);
  }
}

function setBusy(b){
  $('send').disabled=b; $('send2').disabled=b;
  $('send').title = b? '模型运行中…':'发送';
  const showStop = !!(b && canStop);
  if($('stopBtn')) $('stopBtn').style.display = showStop ? 'flex' : 'none';
  if($('stopBtn2')) $('stopBtn2').style.display = showStop ? 'flex' : 'none';
}
function stopGeneration(){
  if(curAbort){ try{ curAbort.abort(); }catch(e){} }
}
