/* 明辨前端 · core.js —— 全局状态与常量 / 工具函数 / 档位与推理强度控件 / 模型选择 / 视图切换 / 启动 boot()
   app.js 拆分模块 1/15（经典脚本，按 index_v2.html 中的脚本标签顺序加载，共享全局作用域）。
   无构建步骤：改完直接用 `node --check src/web/js/*.js src/web/app.js` 做语法校验。 */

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
  document.querySelectorAll('.effortctl').forEach(el => { el.hidden = !ok; });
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
// 把 data-w / data-h 还原成元素尺寸（CSSOM 赋值，不写内联 style 属性，CSP style-src 'self' 下可用）
function applyDataDims(root){
  const box = root || document;
  box.querySelectorAll('[data-w]').forEach(el=>{ el.style.width = el.dataset.w + 'px'; });
  box.querySelectorAll('[data-h]').forEach(el=>{ el.style.height = el.dataset.h + 'px'; });
}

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
$('fold').onclick = ()=>{ $('side').classList.add('hide'); $('unfold').hidden = false; };
$('unfold').onclick = ()=>{ $('side').classList.remove('hide'); $('unfold').hidden = true; };

/* ---------- 启动 ---------- */
async function boot(){
  const r = await api('/v1/me');
  if(!r.ok) return;
  const me = await r.json();
  $('uname').textContent = me.user.name || me.user.id;
  meRole = (me.user && me.user.role) || '';
  if($('navAdmin')) $('navAdmin').hidden = (meRole !== 'admin');
  $('mask').hidden = true;
  $('app').hidden = false;
  if(window.innerWidth <= 820){ $('side').classList.add('hide'); $('unfold').hidden = false; }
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
