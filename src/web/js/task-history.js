/* 明辨前端 · task-history.js —— 异步任务历史页（/v1/tasks 列表 / 详情 / 取消 / 重试 / 续跑 / 报告下载）
   app.js 拆分模块 10/15（经典脚本，按 index_v2.html 中的脚本标签顺序加载，共享全局作用域）。
   无构建步骤：改完直接用 `node --check src/web/js/*.js src/web/app.js` 做语法校验。 */

/* ---------- 异步任务历史（/v1/tasks） ---------- */
const TASK_STATUS_LABEL = {
  pending:'排队中', running:'执行中', success:'已完成', failure:'失败',
  revoked:'已取消', stalled:'中断', interrupted:'待确认',
};
let curTaskId = '';
function taskStatusTag(st){
  const cls = st === 'success' ? 'ok' : (['failure','stalled','revoked'].indexOf(st) >= 0 ? 'no' : '');
  return '<span class="st ' + cls + '">' + esc(TASK_STATUS_LABEL[st] || st || '-') + '</span>';
}
async function renderTasks(){
  const box = $('taskList'); if(!box) return;
  box.innerHTML = '<p class="admmuted">加载中…</p>';
  try{
    const r = await api('/v1/tasks?limit=50');
    if(!r.ok){ box.innerHTML = '<p class="admmuted">加载失败（HTTP '+r.status+'）</p>'; return; }
    const d = await r.json(); const rows = d.tasks || [];
    if($('taskMsg')) $('taskMsg').textContent = '共 ' + rows.length + ' 个任务';
    if(!rows.length){
      box.innerHTML = '<p class="admmuted">暂无异步任务。在对话里发送「深度调研…」会自动创建。</p>';
      return;
    }
    box.innerHTML = '<table class="admtable"><thead><tr>'
      + '<th>时间</th><th>状态</th><th>档位</th><th>提问</th><th>操作</th></tr></thead><tbody>'
      + rows.map(t=>'<tr>'
        + '<td>'+esc(fmtTime(t.created_at))+'</td>'
        + '<td>'+taskStatusTag(t.status)+'</td>'
        + '<td>'+esc(t.tier || '-')+'</td>'
        + '<td class="wrap" style="max-width:360px">'+esc((t.query || '').slice(0, 80))+'</td>'
        + '<td><button class="admbtn" data-tview="'+esc(t.id || '')+'" type="button">查看</button>'
        + (['pending','running'].indexOf(t.status) >= 0
            ? ' <button class="admbtn" data-tcancel="'+esc(t.id || '')+'" type="button">取消</button>' : '')
        + (['failure','stalled'].indexOf(t.status) >= 0
            ? ' <button class="admbtn" data-tretry="'+esc(t.id || '')+'" type="button">重试</button>' : '')
        + '</td></tr>').join('')
      + '</tbody></table>';
    box.querySelectorAll('button[data-tview]').forEach(b=>{
      b.onclick = ()=>viewTask(b.dataset.tview);
    });
    box.querySelectorAll('button[data-tcancel]').forEach(b=>{
      b.onclick = async ()=>{
        if(!confirm('确认取消该任务？')) return;
        b.disabled = true;
        try{
          const rr = await api('/v1/tasks/' + encodeURIComponent(b.dataset.tcancel), {method:'DELETE'});
          if(rr.ok){ await renderTasks(); if(curTaskId === b.dataset.tcancel) await viewTask(curTaskId); }
          else{
            b.disabled = false;
            let msg = 'HTTP '+rr.status; try{ msg = (await rr.json()).detail || msg; }catch(e){}
            $('taskMsg').innerHTML = '<span style="color:var(--warn)">取消失败：'+esc(msg)+'</span>';
          }
        }catch(e){
          b.disabled = false;
          $('taskMsg').innerHTML = '<span style="color:var(--warn)">取消失败：'+esc(String(e))+'</span>';
        }
      };
    });
    box.querySelectorAll('button[data-tretry]').forEach(b=>{
      b.onclick = async ()=>{
        b.disabled = true;
        try{
          const rr = await api('/v1/tasks/' + encodeURIComponent(b.dataset.tretry) + '/retry', {method:'POST', body:'{}'});
          if(rr.ok){ await renderTasks(); }
          else{
            b.disabled = false;
            let msg = 'HTTP '+rr.status; try{ msg = (await rr.json()).detail || msg; }catch(e){}
            $('taskMsg').innerHTML = '<span style="color:var(--warn)">重试失败：'+esc(msg)+'</span>';
          }
        }catch(e){
          b.disabled = false;
          $('taskMsg').innerHTML = '<span style="color:var(--warn)">重试失败：'+esc(String(e))+'</span>';
        }
      };
    });
  }catch(e){ box.innerHTML = '<p class="admmuted">加载失败：'+esc(String(e))+'</p>'; }
}
async function viewTask(tid){
  curTaskId = tid;
  const panel = $('taskDetailPanel'); if(!panel) return;
  panel.style.display = 'block';
  $('taskDetailTitle').textContent = '（' + tid + '）';
  $('taskDetailMeta').innerHTML = '';
  $('taskDetailBody').textContent = '加载中…';
  $('taskDetailActs').innerHTML = '';
  $('taskDetailErr').innerHTML = '';
  const r = await api('/v1/tasks/' + encodeURIComponent(tid));
  if(!r.ok){ $('taskDetailBody').textContent = '加载失败（HTTP '+r.status+'）'; return; }
  const t = (await r.json()).task || {};
  const res = t.result || {};
  const mt = res.meta || {};
  $('taskDetailMeta').innerHTML = taskStatusTag(t.status)
    + '<span class="tag">'+esc(t.tier || '-')+'</span>'
    + (mt.elapsed_sec != null ? '<span class="tag">'+esc(String(mt.elapsed_sec))+'s</span>' : '')
    + (t.result && res.meta ? obsTags(res.meta) : '');
  if(t.status === 'success' && t.result){
    $('taskDetailBody').innerHTML = renderMarkdown(res.content || '（任务成功但没有返回内容）');
    const dl = document.createElement('button');
    dl.className = 'admbtn primary'; dl.type = 'button'; dl.textContent = '下载报告 (.md)';
    dl.onclick = ()=>{
      const safe = String(t.id || 'task').replace(/[^A-Za-z0-9_-]/g, '');
      downloadText('调研报告_' + (safe || 'task') + '.md', res.content || '');
    };
    $('taskDetailActs').appendChild(dl);
    if(t.session_id){
      const ob = document.createElement('button');
      ob.className = 'admbtn'; ob.type = 'button'; ob.textContent = '打开所在会话';
      ob.onclick = async ()=>{ showView('chat'); await openSession(t.session_id, ''); };
      $('taskDetailActs').appendChild(ob);
    }
    const arts = res.artifacts || (res.meta && res.meta.artifacts) || [];
    if(arts.length){
      const names = arts.map(a=>a && (a.name || a.filename)).filter(Boolean);
      if(names.length){
        const span = document.createElement('span');
        span.className = 'admmuted'; span.textContent = '生成文件：' + names.join('、');
        $('taskDetailActs').appendChild(span);
      }
    }
  }else{
    $('taskDetailBody').textContent = t.status === 'interrupted'
      ? '任务在等待人工确认，请回到所在会话点击「确认执行」。'
      : (t.status === 'success' ? '（无结果内容）' : '（任务尚未完成或未成功）');
    if(t.error){
      $('taskDetailErr').innerHTML = '<div class="meta"><span class="tag bad">失败原因</span></div>'
        + '<div class="meta taskerr" style="color:var(--muted)"></div>';
      const det = $('taskDetailErr').querySelector('.taskerr');
      if(det) det.textContent = t.error;
    }
  }
}
