/* 明辨前端 · ops.js —— 运营看板 / 技能 / 账户（renderOpsOverview / renderStats / renderSkills / renderMe）
   app.js 拆分模块 8/15（经典脚本，按 index_v2.html 中的脚本标签顺序加载，共享全局作用域）。
   无构建步骤：改完直接用 `node --check src/web/js/*.js src/web/app.js` 做语法校验。 */

/* ---------- 运营看板 / 技能 / 账户 ---------- */
function opsPct(v){ return (v==null) ? '-' : (Number(v)*100).toFixed(1)+'%'; }
function opsSec(v){ if(v==null) return '-'; const n=Number(v); return n<1 ? Math.round(n*1000)+'ms' : n.toFixed(1)+'s'; }
function opsNum(v){ return (v==null) ? '0' : Number(v).toLocaleString('zh-CN'); }
function opsBarList(rows, labelFn, max){
  return rows.map(x=>{
    const w = max>0 ? Math.max(2, Math.round(x.count / max * 140)) : 2;
    return '<div>'+esc(labelFn(x))+'<span class="cnt">'+(x.count||0)+'</span>'
      + '<span class="bar" data-w="'+w+'"></span></div>';
  }).join('');
}
async function renderOpsOverview(){
  const grid = $('opsGrid'); if(!grid) return;
  const days = $('opsDays') ? $('opsDays').value : '7';
  const scope = ($('opsScope') && !$('opsScope').hidden && $('opsScope').value) || 'self';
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
    '<div class="stat"><b>'+esc(String(v))+'</b><span>'+esc(k)+'</span><span class="admmuted block-mt2">'+esc(sub)+'</span></div>').join('');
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
      + (hd ? '<div class="col degr" data-h="'+hd+'"></div>' : '')
      + '<div class="col" data-h="'+h+'"></div>'
      + '<div class="lab">'+esc(x.date)+'</div>'
      + '<div class="lab">'+(x.requests||0)+'</div></div>';
  }).join('') + '</div>' : '<p class="admmuted">暂无数据</p>';
  applyDataDims($('opsTrend'));

  // 降级原因
  const degr = d.degradation_reasons || [];
  const maxDegr = Math.max(1, ...degr.map(x=>x.count||0));
  $('opsDegr').innerHTML = degr.length
    ? opsBarList(degr, x => degradationLabel(x.code) + '（' + x.code + '）', maxDegr)
    : '<span class="admmuted">时间窗内没有降级记录。</span>';
  applyDataDims($('opsDegr'));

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
  applyDataDims($('opsTools'));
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
  if($('opsScope')) $('opsScope').hidden = (meRole !== 'admin');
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
          '<div class="note-soft mt2">'
          + esc(m.model||'unknown')+'：入 '+m.input_tokens+' / 出 '+m.output_tokens
          + ' token' + (m.cost!=null?' · '+fmtCost(m.cost):'') + '</div>'
        ).join('');
        if(!byModel) byModel = '<div class="note-soft">近 30 天暂无 token 用量</div>';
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
  if(typeof renderMeStorage === 'function') renderMeStorage();
}
function tierRoleLabel(r){
  return ({employee:'员工',manager:'主管',hr:'人事',admin:'管理员'})[r] || (r||'-');
}
