/* 明辨前端 · files.js —— 文件上传（/v1/sessions/{id}/files）
   app.js 拆分模块 7/15（经典脚本，按 index_v2.html 中的脚本标签顺序加载，共享全局作用域）。
   无构建步骤：改完直接用 `node --check src/web/js/*.js src/web/app.js` 做语法校验。 */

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
