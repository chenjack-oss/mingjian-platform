/* 明辨前端入口 app.js —— 事件绑定 + 启动（`if(key) boot()`）。
   业务函数分布在同一目录的 js/*.js（core / sessions / messages / artifacts / chat / tasks / files /
   ops / account / task-history / orgs / admin / prompts / apps / budget）；index_v2.html 里按顺序用脚本标签
   加载它们，本文件必须排最后（全脚本共享全局作用域，无构建步骤）。 */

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
