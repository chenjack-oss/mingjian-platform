/* 明辨前端 · account.js —— 自助数据治理（导出 / 一键清空）、审计日志、智能体状态
   app.js 拆分模块 9/15（经典脚本，按 index_v2.html 中的脚本标签顺序加载，共享全局作用域）。
   无构建步骤：改完直接用 `node --check src/web/js/*.js src/web/app.js` 做语法校验。 */

/* ---------- 自助数据治理：导出 / 一键清空 ---------- */
async function meExport(){
  const msg = $('meDataMsg');
  if(msg) msg.textContent = '正在导出…';
  try{
    const r = await api('/v1/me/export');
    if(!r.ok) throw new Error('HTTP '+r.status);
    const d = await r.json();
    const stamp = new Date().toISOString().slice(0,10).replace(/-/g,'');
    downloadText('明辨_我的数据_'+stamp+'.json', JSON.stringify(d, null, 2));
    const c = d.counts || {};
    let text = '已导出：会话 '+(c.sessions||0)+' · 消息 '+(c.messages||0)
      +' · 文件 '+(c.files||0)+' · 反馈 '+(c.feedback||0)+' · 记忆 '+(c.memories||0)
      +' · 任务 '+(c.tasks||0)+' · 实体 '+(c.entities||0)+'（JSON 文件已下载）';
    // 部分集合超出单次导出上限时不得静默：明确告知导出了多少 / 实际共有多少
    const tr = d.truncated || {};
    const trKeys = Object.keys(tr);
    if(trKeys.length){
      const label = {tasks:'异步任务', entities:'实体图谱', memories:'个人记忆', feedback:'反馈'};
      text += '；注意：' + trKeys.map(k=>{
        const x = tr[k] || {};
        return (label[k]||k)+' 已导出 '+(x.exported||0)+' / 共 '+(x.total||0)+'（上限 '+(x.limit||'-')+'）';
      }).join('、') + '，已被单次导出上限截断（完整条数见 totals）';
    }
    if(msg) msg.textContent = text;
    renderMeStorage();
  }catch(e){
    if(msg) msg.textContent = '导出失败：'+(e && e.message ? e.message : String(e));
  }
}
/* 个人存储用量：上传原件 + 生成产物共用配额（GET /v1/files 的 storage 快照） */
async function renderMeStorage(){
  const box = $('meStorage'); if(!box) return;
  try{
    const r = await api('/v1/files?limit=1');
    if(!r.ok) return;
    const st = (await r.json()).storage || {};
    if(st.unlimited){
      box.textContent = '个人存储：不限制（已用 '+fmtSize(st.used_bytes)+'，MJ_STORAGE_QUOTA_MB=0）';
      return;
    }
    box.textContent = '个人存储：已用 '+fmtSize(st.used_bytes)+' / '+fmtSize(st.limit_bytes)
      +'（上传 '+fmtSize(st.upload_bytes)+' + 生成产物 '+fmtSize(st.artifact_bytes)+'）· 剩余 '
      +fmtSize(st.remaining_bytes)+'（产物与上传共用同一配额）';
  }catch(e){}
}
async function mePurge(){
  const msg = $('meDataMsg');
  const typed = window.prompt('此操作不可恢复：将清空你的会话/消息/上传文件/反馈/异步任务/个人记忆与实体图谱。\n请输入 DELETE 确认：');
  if(typed !== 'DELETE'){
    if(msg) msg.textContent = '未确认，已取消清空。';
    return;
  }
  if(msg) msg.textContent = '正在清空…';
  try{
    const r = await api('/v1/me/purge', {method:'POST', body:JSON.stringify({confirm:'DELETE'})});
    const d = await r.json();
    if(!r.ok) throw new Error(d.detail || ('HTTP '+r.status));
    const x = d.deleted || {};
    if(msg) msg.textContent = '已清空：会话 '+esc(String(x.sessions||0))+' · 消息 '+esc(String(x.messages||0))
      +' · 文件 '+esc(String(x.files||0))+' · 任务 '+esc(String(x.tasks||0))+' · 记忆 '+esc(String(x.memories||0))
      +' · 实体 '+esc(String(x.entities||0))+'（账号与 Key、用量账本、审计日志保留）';
    try{ await refreshList(); }catch(_e){}
    renderMeStorage();
  }catch(e){
    if(msg) msg.textContent = '清空失败：'+(e && e.message ? e.message : String(e));
  }
}
async function renderKbStatus(){
  const box = $('kbStatus'); if(!box) return;
  box.innerHTML = '<div class="panel"><h3>知识库（RAG）</h3><p>正在探活…（首次约 1~2 秒）</p></div>';
  try{
    const r = await api('/v1/kb/status');
    if(!r.ok) throw new Error('HTTP '+r.status);
    const d = await r.json();
    const st = d.connected ? '<span class="st ok">已接入</span>' : '<span class="st no">未就绪</span>';
    const fmt = v => (v===null || v===undefined || v==='') ? '-' : v;
    const ch = d.channels || {};
    const mcp = ch.mcp || {}, http = ch.http || {};
    box.innerHTML = '<div class="panel"><h3>知识库（RAG） '+st+'</h3>'
      + '<p>文档条数 <b>'+fmt(d.doc_count)+'</b> · 检索后端 '+esc(fmt(d.backend))
      + ' · 索引 '+esc(fmt(d.index))+' · 向量维度 '+esc(String(fmt(d.embedding_dim)))
      + ' · 重排 '+(d.reranker?'开':'关')+' · 自适应路由 '+(d.route?'开':'关')+'</p>'
      + '<p>可用通道：MCP '+(mcp.ok?('✅ '+esc((mcp.tools||[]).join(' / '))):'—')
      + ' · HTTP '+(http.ok?'✅':'—')+(d.error?(' · '+esc(String(d.error))):'')+'</p>'
      + (d.mock?'<p><span class="st no">当前为 mock 模式（检索结果不代表真实索引）</span></p>':'')
      + '<p>自动档/检索档提问会先做一次 kb_lookup 预检索（相关度达标才注入原文片段），'
      + '回答底部可展开「参考来源」查看出处；未命中时会如实说明知识库未覆盖。</p></div>';
  }catch(e){
    box.innerHTML = '<div class="panel"><h3>知识库（RAG）<span class="st no">探活失败</span></h3><p>'+esc(String(e))+'</p></div>';
  }
}

/* ---------- 审计日志（P-4） ---------- */
const AUDIT_LABEL = {
  user_create:'创建用户', user_update:'修改用户', user_rotate_key:'轮换 Key', task_cancel:'取消任务', task_resume:'续跑任务',
  memory_delete:'删除记忆', session_delete:'删除会话', file_delete:'删除文件',
  artifact_delete:'删除生成产物', data_purge:'清空我的数据',
  org_create:'创建组织', org_delete:'删除组织',
  org_add_member:'添加组织成员', org_update_member:'修改成员角色',
  org_remove_member:'移除组织成员', org_quota_update:'修改组织配额',
  dept_create:'新建部门', dept_update:'修改部门', dept_delete:'删除部门',
  dept_assign_member:'成员分配部门', dept_remove_member:'成员移出部门',
  prompt_create:'新建 Prompt 版本', prompt_promote:'发布 Prompt 版本',
  prompt_canary:'设置 Prompt 灰度', prompt_rollback:'回滚 Prompt 版本',
  app_create:'创建应用', app_update:'修改应用', app_delete:'删除应用',
  app_key_create:'签发应用 Key', app_key_rotate:'轮换应用 Key', app_key_revoke:'吊销应用 Key',
};
async function renderAudit(){
  const box = $('auditList'); if(!box) return;
  const wrap = $('auditAllWrap'), cb = $('auditAll');
  const isAdmin = meRole === 'admin';
  if(wrap) wrap.hidden = !isAdmin;
  if(cb && !isAdmin) cb.checked = false;
  const wantAll = !!(cb && cb.checked && isAdmin);
  const r = await api('/v1/audit?limit=100' + (wantAll ? '&all=1' : ''));
  if(!r.ok){
    let msg = 'HTTP '+r.status; try{ msg = (await r.json()).detail || msg; }catch(e){}
    box.innerHTML = '<div class="panel"><p>审计日志加载失败：'+esc(msg)+'</p></div>';
    return;
  }
  const d = await r.json();
  const rows = d.audit||[];
  if($('auditScope')) $('auditScope').textContent = (d.scope === 'all' ? '当前：全部用户' : '当前：仅我的操作')
    + '（' + rows.length + ' 条）';
  if(!rows.length){
    box.innerHTML = '<div class="panel"><h3>暂无审计记录</h3>'
      +'<p>关键操作（建用户/取消任务/续跑/删记忆/组织成员变更）会在这里留痕。</p></div>';
    return;
  }
  box.innerHTML = rows.map(a=>{
    const t = a.created_at ? new Date(a.created_at).toLocaleString('zh-CN') : '';
    return '<div class="panel"><h3>'+esc(AUDIT_LABEL[a.action]||a.action||'操作')+'</h3>'
      +'<p>'+(wantAll && a.user_id ? '用户 '+esc(String(a.user_id))+' · ' : '')
      + (a.target?'目标 '+esc(String(a.target)):'')
      + (a.detail?' · '+esc(String(a.detail)):'')
      + (t?' · '+esc(t):'')+'</p></div>';
  }).join('');
}

/* ---------- 智能体（P-4 动态注册） ---------- */
const SUBAGENT_LABEL = {
  'kb-analyst':'知识库分析','db-analyst':'数据查询（只读）',
  'web-analyst':'联网检索','doc-analyst':'文档产出',
};
async function renderAgents(){
  const box = $('subagentList'); if(!box) return;
  // /health 是重端点（探活缓存/Langfuse/MCP/RAG，实测 2s+），先渲染加载态，
  // 数据回来再填充 —— 否则用户看到的是空白页，会以为功能坏了。
  box.innerHTML = '<div class="panel"><h3>子智能体</h3><p>装配状态加载中…（健康检查约需 2 秒）</p></div>';
  try{
    const r = await api('/health');
    if(!r.ok){ throw new Error('HTTP '+r.status); }
    const d = await r.json();
    const sg = d.subagents || {};
    if(sg.enabled === false){
      box.innerHTML = '<div class="panel"><h3>子智能体 <span class="st no">已关闭</span></h3>'
        +'<p>总开关 MJ_SUBAGENTS_ENABLED=0，当前无子智能体。</p></div>';
      return;
    }
    const active = sg.active||[];
    const byTier = sg.by_tier||{};
    if(!active.length){
      box.innerHTML = '<div class="panel"><h3>子智能体 <span class="st no">未装配</span></h3>'
        +'<p>当前没有生效的子智能体。</p></div>';
      return;
    }
    const cards = active.map(n=>
      '<div class="panel"><h3>'+(SUBAGENT_LABEL[n]||n)
      +' <span class="st ok">已装配</span></h3>'
      +'<p class="mono-sm">'+esc(n)+'</p></div>'
    ).join('');
    const tierRows = Object.keys(byTier).map(t=>
      '<div class="note-soft mt2">'
      + esc(t)+' 档 → '+(byTier[t].length? byTier[t].join(' · ') : '（不派发）')+'</div>'
    ).join('');
    box.innerHTML = '<div class="panel"><h3>子智能体编排 <span class="st ok">'
      +active.length+' 个生效</span></h3>'
      +'<p>按档位动态装配（环境变量可覆盖/禁用），详见 /health。</p>'
      + tierRows + '</div>' + cards;
  }catch(e){
    box.innerHTML = '<div class="panel"><h3>子智能体 <span class="st no">查询失败</span></h3>'
      +'<p>'+esc(String(e))+'</p></div>';
  }
}
