'use strict';
const $ = id => document.getElementById(id);
const MIB = 1024 * 1024;
const rows = [];
let nextKey = 0;
let uploading = false;
let clearing = false;
let zipping = false;
let polling = false;
let pollTimer = null;
let failures = 0;
const activeStates = new Set(['uploading','queued','converting','receiving']);
const isActive = row => activeStates.has(row.status);
const selected = () => rows.filter(row => row.status === 'selected');
const completed = () => rows.filter(row => row.status === 'done');
const sizeOf = list => list.reduce((sum,row) => sum + (row.file?.size || 0),0);
const formatSize = n => n < 1024 ? n + ' B' : n < MIB ? (n / 1024).toFixed(1) + ' KB' : (n / MIB).toFixed(1) + ' MB';
const busy = () => uploading || clearing || zipping || rows.some(r => r.deleting);
const notice = message => { $('notice').textContent = message || ''; $('notice').hidden = !message; };
function node(tag, cls, text) {
  const el = document.createElement(tag);
  if (cls) el.className = cls;
  if (text !== undefined) el.textContent = text;
  return el;
}
async function api(url, options = {}, timeout = 15000) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeout);
  try {
    return await fetch(url, {...options, cache:'no-store', signal:controller.signal});
  } finally { clearTimeout(timer); }
}
async function readJson(response) {
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.error || '通信エラー（' + response.status + '）');
  return data;
}
function action(label, kind, handler, row, key) {
  const b = node('button','button ' + kind,label);
  b.type = 'button'; b.dataset.key = row.key; b.dataset.action = key;
  b.disabled = busy() || Boolean(row.deleting);
  b.setAttribute('aria-label',row.name + '：' + label);
  b.addEventListener('click', handler);
  return b;
}
function link(label, path, row, preview = false) {
  const a = node('a','button ' + (preview ? 'secondary' : 'primary'),label);
  a.href = path + encodeURIComponent(row.jobId);
  a.setAttribute('aria-label',row.name + '：' + label);
  a.dataset.key = row.key; a.dataset.action = preview ? 'preview' : 'download';
  if (preview) { a.target = '_blank'; a.rel = 'noopener noreferrer'; }
  return a;
}
function render() {
  const pending = selected(), done = completed();
  const focus = document.activeElement;
  const focusedKey = focus?.dataset?.key, focusedAction = focus?.dataset?.action;
  $('total').textContent = rows.length + '件';
  $('convertBtn').disabled = busy() || !pending.length || pending.length > 10 || sizeOf(pending) > 100 * MIB;
  $('convertBtn').textContent = uploading ? 'アップロード中…' : pending.length ? pending.length + '件をPDFに変換' : 'PDFに変換する';
  $('clearBtn').disabled = busy() || !rows.length || rows.some(isActive);
  $('emptyState').hidden = rows.length > 0;
  const submitted = rows.filter(r => r.status !== 'selected');
  const running = submitted.filter(isActive).length;
  const errors = submitted.filter(r => r.status === 'error').length;
  $('progressArea').hidden = submitted.length === 0;
  const processed = done.length + errors;
  $('progress').max = Math.max(1,submitted.length);
  $('progress').value = processed;
  $('progressCount').textContent = processed + ' / ' + submitted.length + '件';
  $('summary').textContent = '完了 ' + done.length + '件・処理中/待ち ' + running + '件・失敗 ' + errors + '件';
  const fragment = document.createDocumentFragment();
  for (const row of rows) {
    const li = node('li','file-row');
    li.append(node('span','doc-mark',row.status === 'done' ? 'PDF' : 'WORD'));
    const details = node('div','file-details');
    details.append(node('div','file-title',row.name));
    let meta = row.status === 'done' ? (row.outputName || 'PDF') + ' · ' + formatSize(row.pdfSize || 0) : formatSize(row.fileSize);
    if (row.status === 'done' && row.expiresAt) meta += ' · 保存期限 ' + new Date(row.expiresAt * 1000).toLocaleTimeString('ja-JP',{hour:'2-digit',minute:'2-digit'});
    details.append(node('p','file-meta',meta));
    const labels = {selected:'選択済み',uploading:'アップロード中',receiving:'受付中',queued:'変換待ち',converting:'PDFに変換中',done:'変換完了',error:'変換できませんでした'};
    details.append(node('p','status ' + row.status, row.deleting ? '削除中…' : labels[row.status] || '状態を確認中'));
    if (row.error) details.append(node('p','file-meta',row.error));
    li.append(details);
    const actions = node('div','row-actions');
    if (row.status === 'done') {
      actions.append(link('プレビュー','/preview/',row,true),link('PDF保存','/download/',row));
    }
    if (row.status === 'error' && row.file) actions.append(action('再試行','secondary',() => retryRow(row),row,'retry'));
    if (!isActive(row)) actions.append(action('削除','secondary remove',() => removeRow(row),row,'remove'));
    li.append(actions);
    fragment.append(li);
  }
  $('fileList').replaceChildren(fragment);
  if (focusedKey && focusedAction) {
    const replacement = [...$('fileList').querySelectorAll('[data-key]')].find(el => el.dataset.key === focusedKey && el.dataset.action === focusedAction);
    if (replacement && !replacement.disabled) replacement.focus({preventScroll:true});
  }
  $('zipArea').hidden = done.length < 2;
  $('zipSummary').textContent = done.length + '件のPDFをまとめて保存';
  $('zipBtn').disabled = busy() || done.length < 2;
  $('zipBtn').textContent = zipping ? 'ZIPを作成中…' : 'ZIPで一括保存';
}
function addFiles(files) {
  if (clearing) { notice('削除処理の終了後に追加してください。'); return; }
  const messages = [];
  for (const file of files) {
    if (!/\.(docx|doc)$/i.test(file.name)) {messages.push(file.name + '：DOCX・DOCのみ対応');continue;}
    if (!file.size || file.size > 50*MIB) {messages.push(file.name + '：空ファイルまたは50MB超過');continue;}
    const pending = selected();
    if (rows.length >= 32 || pending.length >= 10 || sizeOf(pending)+file.size > 100*MIB) {
      messages.push(file.name + '：選択上限に達しました'); continue;
    }
    rows.push({key:String(++nextKey),name:file.name,file,fileSize:file.size,status:'selected'});
  }
  notice(messages.join(' / '));
  $('fileInput').value = '';
  render();
}
const dropzone = $('dropzone');
for (const event of ['dragenter','dragover']) dropzone.addEventListener(event,e=>{e.preventDefault();dropzone.classList.add('dragover');});
for (const event of ['dragleave','drop']) dropzone.addEventListener(event,e=>{e.preventDefault();dropzone.classList.remove('dragover');});
dropzone.addEventListener('drop',e=>addFiles(e.dataTransfer.files));
document.addEventListener('dragover',e=>e.preventDefault());
document.addEventListener('drop',e=>e.preventDefault());
$('fileInput').addEventListener('change',e=>addFiles(e.target.files));
$('convertBtn').addEventListener('click',async()=>{
  const batch = selected();
  if (busy() || !batch.length || batch.length > 10 || sizeOf(batch)>100*MIB) return;
  uploading = true; notice('');
  const form = new FormData();
  for (const row of batch) { form.append('files',row.file);row.status='uploading';row.error=''; }
  render();
  try {
    const data = await readJson(await api('/upload',{method:'POST',body:form},180000));
    if (!Array.isArray(data.jobs) || data.jobs.length !== batch.length) throw new Error('受付結果を確認できませんでした。');
    batch.forEach((row,index)=>{
      const result = data.jobs[index];
      if (result.error) { row.status='error'; row.error=String(result.error); }
      else if (/^[0-9a-f]{32}$/.test(result.job_id || '')) {row.jobId=result.job_id;row.status='queued';}
      else {row.status='error';row.error='受付結果が不正です。';}
    });
  } catch(e) {
    for (const row of batch) if (row.status==='uploading') {row.status='error';row.error='受付を確認できませんでした。元のファイルから再試行できます。';}
    notice('アップロードを確認できませんでした。通信状況をご確認ください。受付済みの場合は重複変換になることがあります。');
  } finally { uploading=false; render(); schedulePoll(0); }
});
function schedulePoll(delay = 1500) {
  if (polling || pollTimer !== null || !rows.some(r=>r.jobId && isActive(r))) return;
  pollTimer = setTimeout(poll,delay);
}
async function poll() {
  pollTimer=null;
  if (polling) return;
  polling=true;
  let changed=false, networkError=false;
  try {
    const pending=rows.filter(r=>r.jobId && isActive(r));
    await Promise.all(pending.map(async row=>{
      try {
        const res=await api('/status/'+encodeURIComponent(row.jobId));
        if(res.status===404 || res.status===410){row.status='error';row.error='保存期限切れ、またはサーバーが再起動しました。';changed=true;return;}
        const data=await readJson(res);
        if(!['queued','receiving','converting','done','error'].includes(data.status))throw new Error('状態不明');
        if(row.status!==data.status)changed=true;
        row.status=data.status;
        row.error=data.error || '';
        if(data.status==='done'){row.file=null;row.outputName=data.output_name;row.pdfSize=data.file_size;row.expiresAt=data.expires_at;}
      }catch(e){networkError=true;}
    }));
    failures=networkError?failures+1:0;
    $('connection').hidden=failures<2;
    $('connection').textContent='サーバーに再接続しています。選択ファイルはこの画面に保持されています。';
    if(changed)render();
  } finally {
    polling=false;
    schedulePoll(Math.min(10000,1500*Math.max(1,failures)));
  }
}
async function deleteRemote(row) {
  if(!row.jobId)return;
  const res=await api('/jobs/'+encodeURIComponent(row.jobId),{method:'DELETE'});
  if(res.status!==404 && res.status!==410 && !res.ok)await readJson(res);
  row.jobId=null;
}
async function removeRow(row) {
  if(busy() || isActive(row))return;
  row.deleting=true;render();
  try{await deleteRemote(row);rows.splice(rows.indexOf(row),1);notice('');}
  catch(e){notice('サーバー上の削除を確認できませんでした。再試行してください。');}
  finally{row.deleting=false;render();}
}
async function retryRow(row) {
  if(busy() || !row.file)return;
  if(selected().length>=10 || sizeOf(selected())+row.file.size>100*MIB){notice('現在の選択ファイルを先に変換してください。');return;}
  row.deleting=true;render();
  try{await deleteRemote(row);row.status='selected';row.error='';notice('再試行するファイルを選択しました。「PDFに変換」を押してください。');}
  catch(e){notice('前回の結果を削除できませんでした。再試行してください。');}
  finally{row.deleting=false;render();}
}
$('clearBtn').addEventListener('click',async()=>{
  if(busy() || rows.some(isActive))return;
  clearing=true;render();
  let failed=0;
  try{
    for(const row of [...rows]){
      try{await deleteRemote(row);rows.splice(rows.indexOf(row),1);}
      catch(e){failed++;}
    }
    notice(failed ? failed+'件の削除を確認できませんでした。再試行してください。':'');
  }finally{clearing=false;render();}
});
$('zipBtn').addEventListener('click',async()=>{
  const done=completed();
  if(busy() || done.length<2)return;
  if(done.reduce((n,r)=>n+(r.pdfSize||0),0)>120*MIB){notice('ZIPは合計120MBまでです。個別に保存してください。');return;}
  zipping=true;notice('');render();
  try{
    const res=await api('/download-zip',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({job_ids:done.map(r=>r.jobId)})},120000);
    if(!res.ok)await readJson(res);
    if(!res.headers.get('Content-Type')?.includes('application/zip'))throw new Error('ZIPを確認できませんでした。');
    const url=URL.createObjectURL(await res.blob());
    const a=node('a');a.href=url;a.download='converted-pdfs.zip';document.body.append(a);a.click();a.remove();
    setTimeout(()=>URL.revokeObjectURL(url),60000);
  }catch(e){notice('ZIP保存に失敗しました。'+e.message);}
  finally{zipping=false;render();}
});
setInterval(()=>{
  if(busy())return;
  let changed=false;
  for(const row of completed())if(row.expiresAt && Date.now()>=row.expiresAt*1000){row.status='error';row.error='保存期限が切れました。再度ファイルを追加してください。';changed=true;}
  if(changed)render();
},15000);
render();
