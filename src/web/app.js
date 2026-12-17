/* 明辨前端脚本（2026-12-17 三笔债之三：从单文件 index_v2.html 抽出，行为零改动）。
   仍是全局脚本（无构建步骤）；后续可按模块继续拆分。 */

const K = 'mj_api_key';
let key = localStorage.getItem(K) || '';
let sid = null, tiers = [], meta = null;
const MK = 'mj_model';
let curModel = localStorage.getItem(MK) || '';
let curTier = 'auto', curEffort = '';
let MODELS = [];
let sending = false, canStop = false, curAbort = null;
const TOOL_LABELS = {
  task: '正在委派子智能体',
  internet_search: '正在联网检索',
  list_my_files: '正在查看上传文件',
  read_uploaded_file: '正在读取文件内容',
  write_document: '正在生成文档',
  memory_search: '正在检索记忆',
  memory_entities: '正在查询记忆实体',
  kb_search: '正在检索知识库',
  kb_lookup: '正在查询知识库原文',
  kb_stats: '正在检查知识库状态',
  query_order: '正在查询订单',
  query_stock: '正在查询库存',
  low_stock: '正在查询缺货清单',
  create_ticket: '正在创建工单',
};
function toolLabel(name){
  return TOOL_LABELS[name] || ('正在调用 ' + (name || '工具'));
}
function nearBottom(){
  const el = $('log');
  return el.scrollHeight - el.scrollTop - el.clientHeight < 90;
}
function scrollIfStick(stick){
  if(stick) $('log').scrollTop = $('log').scrollHeight;
}
function addRetryUI(w, query, replay){
  if(!w || w.querySelector('.fb-retry')) return;
  const row = document.createElement('div'); row.className='fb';
  const btn = document.createElement('button');
  btn.className='fb-btn fb-retry'; btn.type='button'; btn.textContent='重试';
  btn.onclick = ()=>{
    if(sending) return;
    try{ w.remove(); }catch(e){}
    enterChatView();
    send(query, replay || undefined);
  };
  row.appendChild(btn); w.appendChild(row);
}

/* ---------- 档位 / 推理强度：两段独立分段控件，欢迎态与对话态共享同一份状态 ---------- */
const TIER_OPTS = [
  ['auto',     '自动', '自动判断档位（按问题类型选能力）'],
  ['direct',   '直接', '直接回答，不带任何工具（最快）'],
  ['tool',     '工具', '可调用工具（读文件等）'],
  ['rag',      '检索', '检索知识库（未接入时如实提示）'],
  ['research', '调研', '深度调研，异步出报告'],
];
const EFFORT_OPTS = [
  ['',    '均衡', '模型默认推理强度（推荐）'],
  ['low', '快速', '低推理强度，最快'],
  ['max', '深度', '最大推理强度，更慢更深'],
];
function paintSeg(id, opts, cur, onPick){
  const el = $(id); if(!el) return;
  el.innerHTML = '';
  opts.forEach(([v,label,title])=>{
    const b = document.createElement('button');
    b.type = 'button'; b.textContent = label; b.title = title;
    if(v === cur) b.classList.add('on');
    b.onclick = ()=>onPick(v);
    el.appendChild(b);
  });
}
/* 推理强度（effort）是 DeepSeek 私有参数，只对 DeepSeek 端点生效；
   选了百炼等非 DeepSeek 模型时隐藏「推理」控件并清空 curEffort，
   避免用户以为设置了强度其实被后端静默忽略。 */
function effortSupported(id){
  if(!id || id === 'auto') return true;      // 系统默认主链路是 DeepSeek
  const m = (MODELS || []).find(x => x.id === id);
  if(!m) return true;
  return (m.provider || '') === 'deepseek';
}
function refreshEffortUI(){
  const ok = effortSupported(curModel);
  if(!ok) curEffort = '';
  document.querySelectorAll('.effortctl').forEach(el => { el.style.display = ok ? '' : 'none'; });
  return ok;
}
function paintControls(){
  refreshEffortUI();
  ['tierSeg','tierSeg2'].forEach(id =>
    paintSeg(id, TIER_OPTS, curTier, v=>{ curTier = v; paintControls(); }));
  ['effortSeg','effortSeg2'].forEach(id =>
    paintSeg(id, EFFORT_OPTS, curEffort, v=>{ curEffort = v; paintControls(); }));
}

/* ---------- 模型选择：按钮 + 浮层列表（来自 /v1/models，不写死） ---------- */
function modelLabel(){
  const m = MODELS.find(x=>x.id === curModel);
  if(m) return m.label;
  const def = MODELS.find(x=>x.default) || MODELS.find(x=>x.ready) || MODELS[0];
  return def ? def.label : ((meta && meta.model && meta.model.main) || '模型未配置');
}
function paintModel(){
  const label = modelLabel();
  $('modelName').textContent = label;
  $('modelName2').textContent = label;
  const pop = $('modelPop');
  pop.innerHTML = '';
  if(!MODELS.length){
    const d = document.createElement('div');
    d.className = 'mprow'; d.style.cursor = 'default';
    d.textContent = '模型列表暂不可用（/v1/models 未返回）';
    pop.appendChild(d); return;
  }
  MODELS.forEach(m=>{
    const b = document.createElement('button');
    b.type = 'button';
    b.className = 'mprow' + (m.id === curModel ? ' on' : '');
    const top = '<span class="mtop">' + esc(m.label)
      + (m.default ? '<em>默认</em>' : '')
      + (m.tags && m.tags.length ? '<span class="mtags">'
          + m.tags.map(t=>'<i>'+esc(t)+'</i>').join('') + '</span>' : '')
      + '</span>';
    const desc = '<span class="mdesc">' + esc(m.description)
      + (m.ready ? '' : ' · 未配置 Key')
      + ((m.provider || '') === 'deepseek' ? '' : ' · 不支持推理强度') + '</span>';
    b.innerHTML = top + desc;
    if(!m.ready){
      // 未配 Key 的供应商选了也调不通，直接禁用并写明原因
      b.disabled = true;
      b.title = '该供应商未配置 API Key';
    }
    b.onclick = ()=>{
      curModel = m.id;
      localStorage.setItem(MK, curModel);
      if(!effortSupported(curModel)) curEffort = '';
      paintModel();
      paintControls();
      togglePop(false);
    };
    pop.appendChild(b);
  });
}
function togglePop(open, btn){
  const pop = $('modelPop');
  const show = (open === undefined) ? pop.hidden : !!open;
  pop.hidden = !show;
  if(show && btn){
    const r = btn.getBoundingClientRect();
    pop.style.left = Math.max(12, Math.min(r.left, window.innerWidth - 324)) + 'px';
    pop.style.bottom = (window.innerHeight - r.top + 8) + 'px';
  }
}

// 服务器上平台挂在 /mj/ 路径下（80 端口与 Yuxi 共用），接口必须带 /mj 前缀；
// 本地直接跑（无前缀）时 BASE 为空串，同一份代码两种部署都能用。
const BASE = location.pathname.indexOf('/mj') === 0 ? '/mj' : '';

const $ = id => document.getElementById(id);
const api = async (path, opt={}) => {
  opt.headers = Object.assign({'X-API-Key': key, 'Content-Type':'application/json'}, opt.headers||{});
  const r = await fetch(BASE + path, opt);
  if (r.status === 401) { localStorage.removeItem(K); location.reload(); }
  return r;
};

/* ---------- 视图切换 ---------- */
let curView = 'chat';
function showView(v){
  curView = v;
  document.querySelectorAll('.nav[data-view]').forEach(x=>x.classList.remove('on'));
  document.querySelector('.nav[data-view="'+v+'"]').classList.add('on');
  document.querySelectorAll('.view').forEach(x=>x.classList.remove('on'));
  $('view-'+v).classList.add('on');
  if(v==='stats') renderStats();
  if(v==='kb'){ renderSkills(); renderKbStatus(); }
  if(v==='space') renderMe();
  if(v==='audit') renderAudit();
  if(v==='agents') renderAgents();
  if(v==='admin') renderAdmin();
  if(v==='orgs') renderOrgs();
  if(v==='tasks') renderTasks();
}
document.querySelectorAll('.nav[data-view]').forEach(b=>{
  b.onclick = ()=>showView(b.dataset.view);
});
$('navNew').onclick = ()=>{ showView('chat'); newSessionUI(); };

/* ---------- 侧栏折叠 ---------- */
$('fold').onclick = ()=>{ $('side').classList.add('hide'); $('unfold').style.display='block'; };
$('unfold').onclick = ()=>{ $('side').classList.remove('hide'); $('unfold').style.display='none'; };

/* ---------- 启动 ---------- */
async function boot(){
  const r = await api('/v1/me');
  if(!r.ok) return;
  const me = await r.json();
  $('uname').textContent = me.user.name || me.user.id;
  meRole = (me.user && me.user.role) || '';
  if($('navAdmin')) $('navAdmin').style.display = (meRole === 'admin') ? 'flex' : 'none';
  $('mask').style.display='none';
  $('app').style.display='flex';
  if(window.innerWidth <= 820){ $('side').classList.add('hide'); $('unfold').style.display='block'; }
  try{
    tiers = (await (await api('/v1/tiers')).json()).tiers;
    meta  = await (await api('/v1/meta')).json();
  }catch(e){ /* meta 拿不到不阻塞聊天 */ }
  try{
    const mr = await api('/v1/models');
    if(mr.ok) MODELS = (await mr.json()).models || [];
  }catch(e){ /* 拿不到就用 meta.model.options 兜底 */ }
  if(!MODELS.length && meta && meta.model && meta.model.options)
    MODELS = meta.model.options;
  // 本地记住的模型可能已下线/未配置 Key → 回落到默认可用模型
  const saved = MODELS.find(m=>m.id === curModel);
  if(!saved || !saved.ready){
    const def = MODELS.find(m=>m.default && m.ready)
             || MODELS.find(m=>m.ready) || MODELS.find(m=>m.default);
    curModel = def ? def.id : '';
  }
  paintControls();
  paintModel();
  renderSkills(); renderStats(); renderMe();
  await refreshList();
}

/* ---------- 会话 ---------- */
function fmtTime(t){
  if(!t) return '';
  // 后端 SQLite 返回的是无时区的 UTC 字符串（如 2026-12-15T19:08:00），
  // 直接 new Date() 会被当成当地时间（差 8 小时）；没有时区标记时按 UTC 解析。
  let iso = String(t);
  if(!/[zZ]|[+-]\d\d:?\d\d$/.test(iso)) iso = iso.replace(' ', 'T') + 'Z';
  const d = new Date(iso);
  if(isNaN(d.getTime())) return '';
  const now = new Date();
  const sameDay = d.toDateString() === now.toDateString();
  const pad = n => String(n).padStart(2,'0');
  return sameDay ? (pad(d.getHours())+':'+pad(d.getMinutes()))
                 : (d.getMonth()+1)+'/'+d.getDate()+' '+pad(d.getHours())+':'+pad(d.getMinutes());
}
async function refreshList(){
  const r = await api('/v1/sessions');
  if(!r.ok) return;
  const list = await r.json();
  const box = $('list'); box.innerHTML='';
  const q = ($('histSearch') ? $('histSearch').value : '').trim().toLowerCase();
  let ss = list.sessions||[];
  if(q) ss = ss.filter(s => (s.title || '新对话').toLowerCase().includes(q));
  if(!ss.length){
    box.innerHTML = '<div class="empty">' + (q ? '没有匹配的会话' : '暂无对话历史') + '</div>';
    return;
  }
  ss.forEach(s=>{
    const d = document.createElement('div');
    d.className = 'hitem' + (s.id===sid?' on':'');
    const title = document.createElement('div'); title.className='htitle';
    title.textContent = s.title || '新对话';
    const tm = document.createElement('div'); tm.className='htime';
    tm.textContent = fmtTime(s.updated_at || s.created_at);
    const acts = document.createElement('div'); acts.className='hacts';
    const ren = document.createElement('button'); ren.className='hact'; ren.type='button';
    ren.textContent='✎'; ren.title='重命名';
    ren.onclick = async (e)=>{
      e.stopPropagation();
      const nt = prompt('重命名会话', s.title || '新对话');
      if(nt === null) return;
      const v = nt.trim(); if(!v) return;
      const rr = await api('/v1/sessions/'+s.id, {method:'PATCH', body: JSON.stringify({title:v})});
      if(rr.ok){ if(s.id===sid) $('title').textContent=v; refreshList(); }
    };
    const del = document.createElement('button'); del.className='hact'; del.type='button';
    del.textContent='×'; del.title='删除会话';
    del.onclick = async (e)=>{
      e.stopPropagation();
      if(!confirm('删除会话「' + (s.title || '新对话') + '」？消息将一并删除。')) return;
      const rr = await api('/v1/sessions/'+s.id, {method:'DELETE'});
      if(rr.ok){
        if(s.id === sid){ newSessionUI(); }
        else refreshList();
      }
    };
    acts.appendChild(ren); acts.appendChild(del);
    d.appendChild(title); d.appendChild(tm); d.appendChild(acts);
    d.onclick = ()=>openSession(s.id, s.title);
    box.appendChild(d);
  });
}

function newSessionUI(){
  // 不立刻建后端会话：首条消息发出时才建（lazy），空态才能显示 hero
  sid = null;
  $('title').textContent = '新对话';
  $('log').innerHTML=''; $('log').style.display='none';
  $('chatTop').style.display='none';
  $('hero').style.display='flex';
  $('heroBottom').style.display='none';
  $('tierBadge').textContent=''; $('srcBadge').style.display='none';
  if($('fileBar')) $('fileBar').innerHTML='';
  refreshList();
}

async function openSession(id, title){
  sid = id;
  enterChatView();
  $('title').textContent = title || '新对话';
  const r = await api('/v1/sessions/'+id);
  if(!r.ok) return;
  const d = await r.json();
  $('log').innerHTML='';
  (d.messages||[]).forEach(m=>paint(m.role, m.content, m.tier, m.meta, m.id));
  $('log').scrollTop = $('log').scrollHeight;
  loadSessionFiles(id);
  refreshList();
}

function showChat(){ showView('chat'); }
function enterChatView(){
  showChat();
  $('hero').style.display='none';
  $('chatTop').style.display='flex';
  $('log').style.display='block';
  $('heroBottom').style.display='flex';
}
function activeInput(){
  return ($('hero').style.display === 'none') ? $('input2') : $('input');
}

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
function renderArtifacts(w, list, beforeEl){
  if(!w || !list || !list.length) return;
  const box = document.createElement('div'); box.className='artifacts';
  list.forEach(a=>{
    const name = a && (a.name || a.filename);
    if(!name) return;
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

/* ---------- 文件上传（真实接口） ---------- */
async function upload(file){
  const s = await ensureSession();
  if(!s) return;
  const fd = new FormData();
  fd.append('file', file);
  try{
    const r = await fetch(BASE+'/v1/sessions/'+s+'/files',
      {method:'POST', headers:{'X-API-Key':key}, body:fd});
    const d = await r.json().catch(()=>({}));
    if(r.ok){
      // 🔴 上传后必须切到对话态：否则提示写进隐藏元素、sid 非空还会让主输入框失效
      enterChatView();
      const rec = d.file || {};
      const name = rec.filename || file.name;
      const size = rec.size != null ? rec.size : file.size;
      paint('system','已上传 '+name+'（'+fmtSize(size)+'），直接提问即可让我读取','',null);
      loadSessionFiles(s);
      const info = $('upInfo2');
      if(info){
        info.innerHTML = '<span class="upinfo">'+esc(name)+' 已上传</span>';
        setTimeout(()=>info.innerHTML='', 4000);
      }
      activeInput().focus();
    }else{
      enterChatView();
      paint('assistant','上传失败：'+(d.detail||r.status),'',null);
    }
  }catch(e){
    enterChatView();
    paint('assistant','上传失败：网络错误 '+e,'',null);
  }
}
$('upBtn').onclick = ()=>$('file').click();
$('upBtn2').onclick = ()=>$('file').click();
$('file').onchange = e=>{ if(e.target.files[0]) upload(e.target.files[0]); e.target.value=''; };

/* ---------- 运营看板 / 技能 / 账户 ---------- */
function opsPct(v){ return (v==null) ? '-' : (Number(v)*100).toFixed(1)+'%'; }
function opsSec(v){ if(v==null) return '-'; const n=Number(v); return n<1 ? Math.round(n*1000)+'ms' : n.toFixed(1)+'s'; }
function opsNum(v){ return (v==null) ? '0' : Number(v).toLocaleString('zh-CN'); }
function opsBarList(rows, labelFn, max){
  return rows.map(x=>{
    const w = max>0 ? Math.max(2, Math.round(x.count / max * 140)) : 2;
    return '<div>'+esc(labelFn(x))+'<span class="cnt">'+(x.count||0)+'</span>'
      + '<span class="bar" style="width:'+w+'px"></span></div>';
  }).join('');
}
async function renderOpsOverview(){
  const grid = $('opsGrid'); if(!grid) return;
  const days = $('opsDays') ? $('opsDays').value : '7';
  const scope = ($('opsScope') && $('opsScope').style.display !== 'none' && $('opsScope').value) || 'self';
  grid.innerHTML = '<div class="stat"><b>…</b><span>加载中</span></div>';
  $('opsHint').textContent = '加载中…';
  let d;
  try{
    const r = await api('/v1/stats/overview?days=' + encodeURIComponent(days) + '&scope=' + encodeURIComponent(scope));
    if(!r.ok){
      let msg = 'HTTP '+r.status; try{ msg = (await r.json()).detail || msg; }catch(e){}
      grid.innerHTML = '<div class="stat"><b>-</b><span>'+esc(msg)+'</span></div>';
      $('opsHint').textContent = '';
      return;
    }
    d = await r.json();
  }catch(e){
    grid.innerHTML = '<div class="stat"><b>-</b><span>加载失败</span></div>';
    $('opsHint').textContent = String(e);
    return;
  }
  const o = d.overview || {}; const fb = d.feedback || {};
  const items = [
    ['请求数', opsNum(o.requests), (d.scope==='all' ? '活跃用户 '+opsNum(o.active_users) : '时间窗内 assistant 回复')],
    ['成功率', opsPct(o.success_rate), '未降级 / 总请求'],
    ['降级数', opsNum(o.degraded), '降级率 '+opsPct(o.degraded_rate)],
    ['平均耗时', opsSec(o.avg_sec), 'P50 '+opsSec(o.p50_sec)+' · 成功对话'],
    ['P95 耗时', opsSec(o.p95_sec), '样本 '+opsNum(o.latency_sample_n)+' · 不含调研/中断'],
    ['来源覆盖率', opsPct(o.source_coverage), '带结构化来源的回复占比'],
    ['反馈好评率', opsPct(fb.positive_rate), '👍 '+opsNum(fb.up)+' / 👎 '+opsNum(fb.down)],
    ['缓存命中', opsNum(o.cache_hits), 'Tokens 入 '+opsNum(o.tokens_input)+' / 出 '+opsNum(o.tokens_output)],
    ['深度调研（异步）', opsNum((d.research||{}).requests), '平均 '+opsSec((d.research||{}).avg_sec)+' / P95 '+opsSec((d.research||{}).p95_sec)],
  ];
  grid.innerHTML = items.map(([k,v,sub])=>
    '<div class="stat"><b>'+esc(String(v))+'</b><span>'+esc(k)+'</span><span class="admmuted" style="display:block;margin-top:2px">'+esc(sub)+'</span></div>').join('');
  $('opsHint').textContent = (d.scope==='all'?'全平台':'仅我') + ' · 最近 ' + d.days + ' 天 · 更新于 ' + fmtTime(d.generated_at);

  // 每日趋势（柱高按请求数，降级部分用另一根柱对比）
  const days_ = d.by_day || [];
  const maxReq = Math.max(1, ...days_.map(x=>x.requests||0));
  $('opsTrendHint').textContent = '（柱高=请求数，橙色=降级数）';
  $('opsTrend').innerHTML = days_.length ? '<div class="opsbars">' + days_.map(x=>{
    const h = Math.max(2, Math.round((x.requests||0)/maxReq*70));
    const hd = x.degraded ? Math.max(2, Math.round((x.degraded||0)/maxReq*70)) : 0;
    const tip = x.date+'：请求 '+(x.requests||0)+'，降级 '+(x.degraded||0)+'，来源 '+(x.sources||0)+'，平均 '+opsSec(x.avg_sec);
    return '<div class="opsbar" title="'+esc(tip)+'">'
      + (hd ? '<div class="col degr" style="height:'+hd+'px"></div>' : '')
      + '<div class="col" style="height:'+h+'px"></div>'
      + '<div class="lab">'+esc(x.date)+'</div>'
      + '<div class="lab">'+(x.requests||0)+'</div></div>';
  }).join('') + '</div>' : '<p class="admmuted">暂无数据</p>';

  // 降级原因
  const degr = d.degradation_reasons || [];
  const maxDegr = Math.max(1, ...degr.map(x=>x.count||0));
  $('opsDegr').innerHTML = degr.length
    ? opsBarList(degr, x => degradationLabel(x.code) + '（' + x.code + '）', maxDegr)
    : '<span class="admmuted">时间窗内没有降级记录。</span>';

  // 档位表现
  const tiersObj = d.by_tier || {};
  const tierKeys = Object.keys(tiersObj);
  $('opsTiers').innerHTML = tierKeys.length
    ? '<table class="admtable"><thead><tr><th>档位</th><th>请求数</th><th>成功率</th><th>降级</th><th>来源覆盖率</th><th>平均耗时</th></tr></thead><tbody>'
      + tierKeys.map(t=>{ const a=tiersObj[t]; return '<tr>'
        + '<td>'+esc(tierLabel(t) || t)+'</td>'
        + '<td>'+esc(String(a.requests||0))+'</td>'
        + '<td>'+esc(opsPct(a.success_rate))+'</td>'
        + '<td>'+esc(String(a.degraded||0))+'</td>'
        + '<td>'+esc(opsPct(a.source_coverage))+'</td>'
        + '<td>'+esc(opsSec(a.avg_sec))+'</td></tr>'; }).join('')
      + '</tbody></table>'
    : '<p class="admmuted">暂无档位数据</p>';

  // 高频工具
  const tools = d.tools_top || [];
  const maxTool = Math.max(1, ...tools.map(x=>x.count||0));
  $('opsTools').innerHTML = tools.length
    ? opsBarList(tools, x => x.name, maxTool)
    : '<span class="admmuted">时间窗内没有工具调用记录。</span>';
}
async function renderStats(){
  const r = await api('/v1/usage');
  if(!r.ok) return;
  const d = await r.json();
  const s = d.summary||{};
  const items = [
    ['消息数', s['message']||0],
    ['联网检索', s['tool:internet_search']||0],
    ['写文档', s['tool:write_document']||0],
    ['上传文件', s['upload']||0],
    ['降级次数', Object.keys(s).filter(k=>k.startsWith('degraded:'))
      .reduce((a,k)=>a+s[k],0)],
  ];
  $('statGrid').innerHTML = items.map(([k,v])=>
    '<div class="stat"><b>'+v+'</b><span>'+k+'</span></div>').join('');
  if($('opsScope')) $('opsScope').style.display = (meRole === 'admin') ? '' : 'none';
  await renderOpsOverview();

  // P-4：token 成本核算。token 数是客观记账，成本按配置单价换算（未配单价只报 token）。
  const costEl = document.getElementById('costPanel');
  if(costEl){
    try{
      const cr = await api('/v1/cost?since_days=30');
      if(cr.ok){
        const cd = await cr.json();
        const t = cd.totals||{};
        const fmtCost = v => (v==null||v===0) ? '未计费' : ('¥'+Number(v).toFixed(4));
        let byModel = (cd.by_model||[]).map(m =>
          '<div style="font-size:12.5px;color:#8a8f99;margin-top:2px">'
          + esc(m.model||'unknown')+'：入 '+m.input_tokens+' / 出 '+m.output_tokens
          + ' token' + (m.cost!=null?' · '+fmtCost(m.cost):'') + '</div>'
        ).join('');
        if(!byModel) byModel = '<div style="font-size:12.5px;color:#8a8f99">近 30 天暂无 token 用量</div>';
        costEl.innerHTML = '<h3>Token 成本 <span class="st ok">近 30 天</span></h3>'
          + '<p>输入 '+t.input_tokens+' token · 输出 '+t.output_tokens+' token'
          + ' · 合计 '+fmtCost(t.cost)+'</p>' + byModel;
      }
    }catch(e){ /* cost 拿不到不影响主视图 */ }
  }

  const q = d.quota||{}; const qu = q.user||{}; const qt = q.today||{};
  const fmtQ = (b, used) => {
    if(!b) return '-';
    if(b.unlimited) return '今日已用 ' + used + ' / 不限制';
    return '今日已用 ' + used + ' / 上限 ' + b.limit + '（' + (b.source === 'user' ? '按用户覆盖' : '平台默认') + '，剩余 ' + b.remaining + '）';
  };
  if($('quotaInfo')){
    $('quotaInfo').innerHTML = '消息：' + esc(fmtQ(qu.messages, qt.messages || 0))
      + '<br>检索：' + esc(fmtQ(qu.searches, qt.searches || 0))
      + '<br><span class="admmuted">每日配额硬限流已生效（UTC 0 点重置）；请求带 X-Org-Id 时另受组织共享池约束</span>';
  }
}

function renderSkills(){
  const box = $('skillList'); if(!box) return;
  const skills = (meta&&meta.skills)||[];
  box.innerHTML = skills.map(sk=>
    '<div class="panel"><h3>'+ (sk.name||sk.id) +' <span class="st ok">已挂载</span></h3>'
    +'<p>'+ (sk.description||'') + (sk.version? ' · v'+sk.version:'') +'</p></div>'
  ).join('') || '<div class="panel"><h3>技能 <span class="st no">未挂载</span></h3>'
    +'<p>skills 目录为空或容器内未挂载。</p></div>';
}

async function renderMe(){
  const r = await api('/v1/me');
  if(!r.ok) return;
  const d = await r.json(); const u = d.user || {};
  $('meInfo').innerHTML = '姓名 <b>'+esc(u.name||'-')+'</b> · 用户 ID <code>'+esc(u.id||'-')+'</code>'
    +' · 角色 '+esc(tierRoleLabel(u.role))+' · 部门 '+esc(u.dept_id||'未分配')
    +' · 密级 '+esc(String(u.secret_clearance==null?'-':u.secret_clearance))
    +' · Key 前缀 '+esc((u.api_key_prefix||'')+'…');
  const el = $('meDefaults');
  if(el){
    const mm = (meta && meta.model) || {};
    el.textContent = '默认档位：自动（auto，由系统判断直答/检索/调研）· 默认模型：'
      + (mm.main || '未配置') + ' · 上下文轮数：' + ((meta && meta.context_turns) || '-');
  }
}
function tierRoleLabel(r){
  return ({employee:'员工',manager:'主管',hr:'人事',admin:'管理员'})[r] || (r||'-');
}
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
    if(msg) msg.textContent = '已导出：会话 '+(c.sessions||0)+' · 消息 '+(c.messages||0)
      +' · 文件 '+(c.files||0)+' · 反馈 '+(c.feedback||0)+'（JSON 文件已下载）';
  }catch(e){
    if(msg) msg.textContent = '导出失败：'+(e && e.message ? e.message : String(e));
  }
}
async function mePurge(){
  const msg = $('meDataMsg');
  const typed = window.prompt('此操作不可恢复：将清空你的会话/消息/上传文件/反馈/异步任务/个人记忆。\n请输入 DELETE 确认：');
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
      +'（账号与 Key、用量账本、审计日志保留）';
    try{ await refreshList(); }catch(_e){}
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
  memory_delete:'删除记忆', session_delete:'删除会话', file_delete:'删除文件', data_purge:'清空我的数据',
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
  if(wrap) wrap.style.display = isAdmin ? 'inline-flex' : 'none';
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
      +'<p style="font-family:ui-monospace,monospace;font-size:12px">'+esc(n)+'</p></div>'
    ).join('');
    const tierRows = Object.keys(byTier).map(t=>
      '<div style="font-size:12.5px;color:#8a8f99;margin-top:2px">'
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

/* ---------- 管理后台（管理员可见） ---------- */
const ADM_TOK = 'mj_admin_token';   // 只存 sessionStorage：关闭标签页即清
let meRole = '';
function admTok(){ return sessionStorage.getItem(ADM_TOK) || ''; }
async function adminFetch(path, opt={}){
  opt.headers = Object.assign({'X-Admin-Token': admTok(), 'Content-Type':'application/json'}, opt.headers||{});
  return fetch(BASE + path, opt);
}
function copyText(text, btn){
  const done = ok=>{ if(!btn) return; const old=btn.textContent; btn.textContent= ok?'已复制':'复制失败';
    setTimeout(()=>{ btn.textContent=old; }, 1200); };
  try{
    if(navigator.clipboard && navigator.clipboard.writeText){
      navigator.clipboard.writeText(text).then(()=>done(true), ()=>done(false));
    }else{
      const ta=document.createElement('textarea'); ta.value=text; document.body.appendChild(ta);
      ta.select(); const ok=document.execCommand('copy'); ta.remove(); done(ok);
    }
  }catch(e){ done(false); }
}
function showSecretKey(title, keyVal, hint){
  const box = $('admNewKey'); if(!box) return;
  box.innerHTML = '<div class="keybox"><b>'+esc(title)+'</b><br>'
    + '<code>'+esc(keyVal)+'</code> '
    + '<button class="admbtn" id="admCopyKey" type="button">复制</button><br>'
    + '<span class="admmuted">'+esc(hint || '请立即保存，服务端只存哈希。')+'</span></div>';
  const cp = $('admCopyKey');
  if(cp) cp.onclick = ()=>copyText(keyVal, cp);
}
async function admLoadFeedback(){
  const box = $('admFeedback'); if(!box) return;
  if(!admTok()){ box.innerHTML = '<p class="admmuted">请先输入管理员令牌。</p>'; return; }
  box.innerHTML = '<p class="admmuted">加载中…</p>';
  const rating = $('admFbFilter') ? $('admFbFilter').value : '';
  let url = '/v1/feedback?limit=100';
  if(rating === '1' || rating === '-1') url += '&rating=' + rating;
  let r;
  try{ r = await adminFetch(url); }
  catch(e){ box.innerHTML = '<p class="admmuted">网络错误：'+esc(String(e))+'</p>'; return; }
  if(!r.ok){
    let msg = 'HTTP '+r.status; try{ msg = (await r.json()).detail || msg; }catch(e){}
    box.innerHTML = '<p class="admmuted">加载失败：'+esc(msg)+'</p>';
    $('admFbSummary').textContent = '';
    return;
  }
  const d = await r.json(); const rows = d.feedback || [];
  $('admFbSummary').textContent = '（共 ' + rows.length + ' 条）';
  if(!rows.length){ box.innerHTML = '<p class="admmuted">暂无反馈记录。</p>'; return; }
  box.innerHTML = '<table class="admtable"><thead><tr>'
    + '<th>时间</th><th>评价</th><th>消息 ID</th><th>会话</th><th>标签</th><th>备注</th>'
    + '</tr></thead><tbody>'
    + rows.map(f=>'<tr>'
      + '<td>'+esc(fmtTime(f.created_at))+'</td>'
      + '<td>'+(Number(f.rating) > 0 ? '👍 有用' : '👎 没用')+'</td>'
      + '<td><code>'+esc(String(f.message_id == null ? '-' : f.message_id))+'</code></td>'
      + '<td><code>'+esc(String(f.session_id || '-'))+'</code></td>'
      + '<td>'+esc(f.reason_tag || '-')+'</td>'
      + '<td class="wrap">'+esc(f.comment || '-')+'</td>'
      + '</tr>').join('')
    + '</tbody></table>';
}
async function admLoadUsers(){
  const box = $('admUsers'); if(!box) return;
  if(!admTok()){ box.innerHTML = '<p class="admmuted">请先输入管理员令牌。</p>'; return; }
  $('admMsg').textContent = '';
  box.innerHTML = '<p class="admmuted">加载中…</p>';
  let r;
  try{ r = await adminFetch('/v1/users'); }
  catch(e){ box.innerHTML = '<p class="admmuted">网络错误：'+esc(String(e))+'</p>'; return; }
  if(!r.ok){
    let msg = 'HTTP '+r.status; try{ msg = (await r.json()).detail || msg; }catch(e){}
    $('admMsg').innerHTML = '<span style="color:var(--warn)">加载失败：'+esc(msg)+'</span>';
    box.innerHTML = '<p class="admmuted">请检查管理员令牌。</p>';
    return;
  }
  const d = await r.json(); const rows = d.users || [];
  admUsersCache = rows;
  $('admUserCount').textContent = '（' + rows.length + ' 个）';
  if(!rows.length){ box.innerHTML = '<p class="admmuted">暂无用户。</p>'; return; }
  box.innerHTML = '<table class="admtable"><thead><tr>'
    + '<th>姓名</th><th>用户 ID</th><th>角色</th><th>部门 / 密级</th><th>状态</th><th>Key 前缀</th><th>操作</th>'
    + '</tr></thead><tbody>'
    + rows.map(u=>'<tr>'
      + '<td title="创建于 '+esc(fmtTime(u.created_at))+'">'+esc(u.name || '-')+'</td>'
      + '<td><code>'+esc(u.id || '')+'</code></td>'
      + '<td>'+esc(tierRoleLabel(u.role))+'</td>'
      + '<td>'+esc(u.dept_id || '-')+' <span class="admmuted">/ ' + esc(String(u.secret_clearance == null ? '-' : u.secret_clearance)) + '</span></td>'
      + '<td>'+(u.status === 'active' ? '<span class="st ok">启用</span>' : '<span class="st no">停用</span>')+'</td>'
      + '<td><code>'+esc((u.api_key_prefix || '') + '…')+'</code></td>'
      + '<td style="white-space:nowrap"><button class="admbtn" data-edit="'+esc(u.id || '')+'" type="button">编辑</button> '
      + '<button class="admbtn" data-toggle="'+esc(u.id || '')+'" data-status="'+esc(u.status || 'active')+'" data-name="'+esc(u.name || u.id || '')+'" type="button">'
      + (u.status === 'active' ? '停用' : '启用') + '</button> '
      + '<button class="admbtn" data-rotate="'+esc(u.id || '')+'" data-name="'+esc(u.name || u.id || '')+'" type="button">轮换 Key</button></td>'
      + '</tr>').join('')
    + '</tbody></table>';
  box.querySelectorAll('button[data-edit]').forEach(btn=>{
    btn.onclick = ()=>admEditUser(btn.dataset.edit);
  });
  box.querySelectorAll('button[data-toggle]').forEach(btn=>{
    btn.onclick = ()=>admToggleUser(btn.dataset.toggle, btn.dataset.status, btn.dataset.name);
  });
  box.querySelectorAll('button[data-rotate]').forEach(btn=>{
    btn.onclick = async ()=>{
      if(!confirm('确认轮换「' + btn.dataset.name + '」的 API Key？旧 Key 宽限期后失效。')) return;
      btn.disabled = true;
      try{
        const rr = await adminFetch('/v1/users/rotate-key', {
          method:'POST', body: JSON.stringify({user_id: btn.dataset.rotate})});
        if(rr.ok){
          const rd = await rr.json();
          showSecretKey('新 API Key（' + btn.dataset.name + '）', rd.api_key,
                        '旧 Key 进入宽限期后失效；请立即保存新 Key（只显示这一次）。');
          admLoadUsers();
        }else{
          btn.disabled = false;
          let msg = 'HTTP '+rr.status; try{ msg = (await rr.json()).detail || msg; }catch(e){}
          $('admMsg').innerHTML = '<span style="color:var(--warn)">轮换失败：'+esc(msg)+'</span>';
        }
      }catch(e){
        btn.disabled = false;
        $('admMsg').innerHTML = '<span style="color:var(--warn)">轮换失败：'+esc(String(e))+'</span>';
      }
    };
  });
}
let admUsersCache = [];
let admEditId = '';
function admEditUser(uid){
  const u = admUsersCache.find(x=>x.id === uid);
  const box = $('admUserEdit'); if(!u || !box) return;
  admEditId = uid;
  $('admEditWho').textContent = '编辑用户：' + (u.name || u.id) + '（' + u.id + '）';
  $('admEditName').value = u.name || '';
  $('admEditRole').value = u.role || 'employee';
  $('admEditDept').value = u.dept_id || '';
  $('admEditClear').value = String(u.secret_clearance == null ? 1 : u.secret_clearance);
  $('admEditStatus').value = u.status || 'active';
  if($('admEditQMsg')) $('admEditQMsg').value = (u.quota_messages_per_day == null ? '' : String(u.quota_messages_per_day));
  if($('admEditQSearch')) $('admEditQSearch').value = (u.quota_searches_per_day == null ? '' : String(u.quota_searches_per_day));
  box.style.display = '';
  $('admEditName').focus();
}
function admCancelEdit(){
  admEditId = '';
  const box = $('admUserEdit'); if(box) box.style.display = 'none';
}
async function admPatchUser(uid, payload){
  const r = await adminFetch('/v1/users/' + encodeURIComponent(uid), {
    method:'PATCH', body: JSON.stringify(payload)});
  if(!r.ok){
    let msg = 'HTTP ' + r.status; try{ msg = (await r.json()).detail || msg; }catch(e){}
    throw new Error(msg);
  }
  return r.json();
}
async function admSaveUser(){
  if(!admEditId) return;
  const payload = {
    name: ($('admEditName').value || '').trim(),
    role: $('admEditRole').value,
    dept_id: ($('admEditDept').value || '').trim(),
    secret_clearance: parseInt($('admEditClear').value, 10),
    status: $('admEditStatus').value,
  };
  const qField = id => { const el = $(id); if(!el) return null; const v = (el.value || '').trim(); return v === '' ? null : Number(v); };
  payload.quota_messages_per_day = qField('admEditQMsg');
  payload.quota_searches_per_day = qField('admEditQSearch');
  for(const k of ['quota_messages_per_day', 'quota_searches_per_day']){
    const v = payload[k];
    if(v !== null && (!Number.isInteger(v) || v < 0)){
      $('admMsg').textContent = '每日配额必须是非负整数（0=不限制，留空=继承平台默认）';
      return;
    }
  }
  if(!payload.name){ $('admEditName').focus(); $('admMsg').textContent = '姓名不能为空'; return; }
  const btn = $('admSave'); btn.disabled = true;
  try{
    const d = await admPatchUser(admEditId, payload);
    const n = Object.keys(d.changed || {}).length;
    const savedId = admEditId;
    admCancelEdit();
    await admLoadUsers();   // 注意顺序：admLoadUsers 开头会清空 admMsg，成功提示必须放它后面
    $('admMsg').innerHTML = '<span style="color:var(--ok, #1f8f4e)">已更新用户 ' + esc(savedId)
      + (n ? '（' + esc(Object.keys(d.changed).join(' / ')) + '）' : '（无变化）') + '</span>';
  }catch(e){
    $('admMsg').innerHTML = '<span style="color:var(--warn)">保存失败：' + esc(String(e.message || e)) + '</span>';
  }finally{ btn.disabled = false; }
}
async function admToggleUser(uid, curStatus, name){
  const next = curStatus === 'active' ? 'disabled' : 'active';
  if(next === 'disabled' && !confirm('确认停用「' + name + '」？停用后该用户所有 API Key 立刻失效。')) return;
  try{
    await admPatchUser(uid, {status: next});
    await admLoadUsers();
    $('admMsg').innerHTML = '<span style="color:var(--ok, #1f8f4e)">已' + (next === 'active' ? '启用' : '停用')
      + '用户 ' + esc(name) + '</span>';
  }catch(e){
    $('admMsg').innerHTML = '<span style="color:var(--warn)">操作失败：' + esc(String(e.message || e)) + '</span>';
  }
}
async function admCreateUser(){
  const name = ($('admName').value || '').trim();
  const role = $('admRole').value || 'employee';
  if(!name){ $('admName').focus(); $('admMsg').textContent = '请填写姓名/备注'; return; }
  if(!admTok()){ $('admMsg').textContent = '请先输入管理员令牌'; return; }
  const btn = $('admCreate'); btn.disabled = true;
  try{
    const r = await adminFetch('/v1/users', {method:'POST', body: JSON.stringify({name, role})});
    if(!r.ok){
      let msg = 'HTTP '+r.status; try{ msg = (await r.json()).detail || msg; }catch(e){}
      $('admMsg').innerHTML = '<span style="color:var(--warn)">创建失败：'+esc(msg)+'</span>';
      return;
    }
    const d = await r.json();
    $('admName').value = '';
    showSecretKey('新用户「' + name + '」的 API Key', d.api_key,
                  '只显示这一次，请立即交给用户保存；库中只有哈希。');
    admLoadUsers();
  }catch(e){
    $('admMsg').innerHTML = '<span style="color:var(--warn)">创建失败：'+esc(String(e))+'</span>';
  }finally{ btn.disabled = false; }
}
function renderAdminModels(){
  const box = $('admModels'); if(!box) return;
  if(!MODELS.length){ box.innerHTML = '<p class="admmuted">模型目录为空（/v1/models 未返回）。</p>'; return; }
  const readyCount = MODELS.filter(m=>m.ready).length;
  $('admModelSummary').textContent = '（' + readyCount + ' / ' + MODELS.length + ' 个可用）';
  box.innerHTML = '<table class="admtable"><thead><tr>'
    + '<th>模型</th><th>ID</th><th>供应商</th><th>标签</th><th>状态</th></tr></thead><tbody>'
    + MODELS.map(m=>'<tr>'
      + '<td>'+esc(m.label || m.id) + (m.default ? ' <span class="admmuted">默认</span>' : '')+'</td>'
      + '<td><code>'+esc(m.id || '')+'</code></td>'
      + '<td>'+esc(m.provider || '-')+'</td>'
      + '<td>'+esc((m.tags || []).join(' / ') || '-')+'</td>'
      + '<td>'+(m.ready ? '<span class="st ok">Key 已配置</span>' : '<span class="st no">Key 未配置</span>')+'</td>'
      + '</tr>').join('')
    + '</tbody></table>';
}
async function renderAdminKb(){
  const box = $('admKb'); if(!box) return;
  box.innerHTML = '<p class="admmuted">正在探活…</p>';
  try{
    const r = await api('/v1/kb/status');
    if(!r.ok) throw new Error('HTTP '+r.status);
    const d = await r.json();
    const fmt = v => (v===null || v===undefined || v==='') ? '-' : v;
    const ch = d.channels || {}; const mcp = ch.mcp || {}, http = ch.http || {};
    $('admKbSummary').textContent = d.connected ? '（已接入 · 文档 ' + fmt(d.doc_count) + ' 条）' : '（未就绪）';
    box.innerHTML = '<div class="admwrap"><table class="admtable"><tbody>'
      + '<tr><th>连接</th><td>'+(d.connected ? '<span class="st ok">已接入</span>' : '<span class="st no">未就绪</span>')+'</td></tr>'
      + '<tr><th>文档条数</th><td>'+esc(String(fmt(d.doc_count)))+'</td></tr>'
      + '<tr><th>检索后端</th><td>'+esc(String(fmt(d.backend)))+'</td></tr>'
      + '<tr><th>索引</th><td>'+esc(String(fmt(d.index)))+'</td></tr>'
      + '<tr><th>向量维度</th><td>'+esc(String(fmt(d.embedding_dim)))+'</td></tr>'
      + '<tr><th>重排 / 路由</th><td>'+(d.reranker?'开':'关')+' / '+(d.route?'开':'关')+'</td></tr>'
      + '<tr><th>MCP 通道</th><td>'+(mcp.ok ? '✅ '+esc((mcp.tools||[]).join(' / ')) : '—')+'</td></tr>'
      + '<tr><th>HTTP 通道</th><td>'+(http.ok ? '✅' : '—')+'</td></tr>'
      + (d.error ? '<tr><th>错误</th><td class="wrap">'+esc(String(d.error))+'</td></tr>' : '')
      + '</tbody></table></div>';
  }catch(e){
    $('admKbSummary').textContent = '（探活失败）';
    box.innerHTML = '<p class="admmuted">探活失败：'+esc(String(e))+'</p>';
  }
}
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

/* ---------- 事件绑定 ---------- */
$('login').onclick = async ()=>{
  key = $('key').value.trim(); if(!key) return;
  localStorage.setItem(K, key); await boot();
};
$('key').addEventListener('keydown', e=>{ if(e.key==='Enter') $('login').click(); });
$('logoutBtn').onclick = (e)=>{ e.stopPropagation(); localStorage.removeItem(K); location.reload(); };
$('send').onclick  = ()=>send();
$('send2').onclick = ()=>send();
$('stopBtn').onclick  = stopGeneration;
$('stopBtn2').onclick = stopGeneration;
// 模型选择浮层：两个入口按钮共用同一个浮层；点空白处 / Esc 关闭
// 高级设置（档位 / 推理强度）：默认收起，普通用户直接提问即可
let advOpen = false;
function toggleAdv(){
  advOpen = !advOpen;
  document.querySelectorAll('.advrow').forEach(el=>{ el.style.display = advOpen ? 'flex' : 'none'; });
  ['advBtn','advBtn2'].forEach(id=>{
    const b = $(id); if(!b) return;
    b.classList.toggle('on', advOpen);
    b.textContent = advOpen ? '收起' : '高级';
  });
}
$('advBtn').onclick = toggleAdv;
$('advBtn2').onclick = toggleAdv;
// 管理后台事件（仅管理员导航可见；接口仍由服务端 X-Admin-Token 强校验）
if($('exportBtn')) $('exportBtn').onclick = exportSession;
if($('taskReload')) $('taskReload').onclick = renderTasks;
if($('auditAll')) $('auditAll').onchange = ()=>{ if(curView === 'audit') renderAudit(); };
// 组织与协作
if($('orgCreate')) $('orgCreate').onclick = orgCreate;
if($('orgAddMember')) $('orgAddMember').onclick = orgAddMember;
if($('orgQuotaSave')) $('orgQuotaSave').onclick = orgSaveQuota;
if($('orgDeptCreate')) $('orgDeptCreate').onclick = orgCreateDept;
if($('orgAssignBtn')) $('orgAssignBtn').onclick = orgAssignDept;
if($('orgDeptName')) $('orgDeptName').addEventListener('keydown', e=>{ if(e.key==='Enter') $('orgDeptCreate').click(); });
if($('orgName')) $('orgName').addEventListener('keydown', e=>{ if(e.key==='Enter') $('orgCreate').click(); });
if($('orgMemberId')) $('orgMemberId').addEventListener('keydown', e=>{ if(e.key==='Enter') $('orgAddMember').click(); });
if($('admLoad')) $('admLoad').onclick = ()=>{
  sessionStorage.setItem(ADM_TOK, ($('admToken').value || '').trim());
  admLoadUsers();
  admLoadFeedback();
  admLoadPrompts();
  admLoadApps();
  admLoadBudgets();
};
if($('admBudgetReload')) $('admBudgetReload').onclick = admLoadBudgets;
if($('admAppCreate')) $('admAppCreate').onclick = admCreateApp;
if($('admAppSave')) $('admAppSave').onclick = admSaveApp;
if($('admAppToggle')) $('admAppToggle').onclick = admToggleApp;
if($('admAppDelete')) $('admAppDelete').onclick = admDeleteApp;
if($('admAppClose')) $('admAppClose').onclick = admCloseApp;
if($('admAppKeyCreate')) $('admAppKeyCreate').onclick = admCreateAppKey;
if($('admPromptCreate')) $('admPromptCreate').onclick = admCreatePromptVersion;
if($('admPromptRollback')) $('admPromptRollback').onclick = admPromptRollback;
if($('admPromptClose')) $('admPromptClose').onclick = admClosePrompt;
if($('admFbLoad')) $('admFbLoad').onclick = admLoadFeedback;
if($('admFbFilter')) $('admFbFilter').onchange = ()=>{ if(admTok()) admLoadFeedback(); };
if($('admClear')) $('admClear').onclick = ()=>{
  sessionStorage.removeItem(ADM_TOK);
  $('admToken').value = '';
  $('admUsers').innerHTML = '<p class="admmuted">令牌已清除。</p>';
  $('admUserCount').textContent = '';
  $('admFeedback').innerHTML = '<p class="admmuted">令牌已清除。</p>';
  $('admFbSummary').textContent = '';
  if($('admPrompts')) $('admPrompts').innerHTML = '<p class="admmuted">令牌已清除。</p>';
  if($('admPromptSummary')) $('admPromptSummary').textContent = '';
  if($('admApps')) $('admApps').innerHTML = '<p class="admmuted">令牌已清除。</p>';
  if($('admAppSummary')) $('admAppSummary').textContent = '';
  if($('admBudgets')) $('admBudgets').innerHTML = '<p class="admmuted">令牌已清除。</p>';
  if($('admBudgetSummary')) $('admBudgetSummary').textContent = '';
  admClosePrompt();
  admCloseApp();
  $('admMsg').textContent = '';
};
if($('meExportBtn')) $('meExportBtn').onclick = meExport;
if($('mePurgeBtn')) $('mePurgeBtn').onclick = mePurge;
if($('admCreate')) $('admCreate').onclick = admCreateUser;
if($('admSave')) $('admSave').onclick = admSaveUser;
if($('admCancel')) $('admCancel').onclick = admCancelEdit;
if($('admKbRefresh')) $('admKbRefresh').onclick = renderAdminKb;
if($('opsDays')) $('opsDays').onchange = renderOpsOverview;
if($('opsScope')) $('opsScope').onchange = renderOpsOverview;
if($('opsRefresh')) $('opsRefresh').onclick = renderOpsOverview;
if($('admToken')) $('admToken').addEventListener('keydown', e=>{ if(e.key==='Enter') $('admLoad').click(); });
if($('admName')) $('admName').addEventListener('keydown', e=>{ if(e.key==='Enter') $('admCreate').click(); });
// 首页示例：点击填入输入框（不直接发送，便于用户修改）
document.querySelectorAll('#samples button').forEach(b=>{
  b.onclick = ()=>{
    const inp = activeInput();
    inp.value = b.dataset.q || '';
    inp.focus();
    inp.dispatchEvent(new Event('input'));
  };
});
$('histSearch').addEventListener('input', ()=>{ refreshList(); });
$('modelPick').onclick  = e=>{ e.stopPropagation(); togglePop(undefined, $('modelPick')); };
$('modelPick2').onclick = e=>{ e.stopPropagation(); togglePop(undefined, $('modelPick2')); };
document.addEventListener('click', e=>{
  if(!e.target.closest('.modelpop') && !e.target.closest('.modelpick')) togglePop(false);
});
document.addEventListener('keydown', e=>{ if(e.key === 'Escape') togglePop(false); });
$('input').addEventListener('keydown', e=>{
  if(e.key==='Enter' && !e.shiftKey && !e.isComposing){ e.preventDefault(); send(); }
});
$('input2').addEventListener('keydown', e=>{
  if(e.key==='Enter' && !e.shiftKey && !e.isComposing){ e.preventDefault(); send(); }
});
// 输入框自适应高度
[$('input'),$('input2')].forEach(t=>{
  t.addEventListener('input', ()=>{ t.style.height='auto';
    t.style.height=Math.min(t.scrollHeight,180)+'px'; });
});

if(key) boot();
