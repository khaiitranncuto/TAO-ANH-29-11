const redoSelection=new Set();
let redoProject;
const $=s=>document.querySelector(s);let state={accounts:[],browsers:[],jobs:[],logs:[],scheduler:{},styles:[],selected_style_id:0,project:{loaded:false}};let audioState={running:false,status:'Chờ tách audio',progress:0,total:0,results:[],output_dir:'',project_root:'',warning:''};let promptProjectRoot='';
const emptyAudioState=audioState;
let imageSnapshot=state,audioSnapshot=audioState;
let refreshRequest=0,appliedRefreshRequest=0;
let promptLoading=false,imageStarting=false,imageStopping=false;
let promptCount=0,promptTarget=0,promptCountTimer=null,promptWasPending=false;
let accountsRenderKey='',jobsRenderKey='',videoExportStarting=false;
async function api(url,options={}){options.headers={'Content-Type':'application/json',...(options.headers||{})};const r=await fetch(url,options);const data=await r.json();if(!r.ok)throw Object.assign(new Error(data.error||'Yêu cầu thất bại'),{status:r.status});return data}
function toast(message){const el=$('#toast');el.textContent=message;el.style.display='block';clearTimeout(el.timer);el.timer=setTimeout(()=>el.style.display='none',3500)}
function esc(value){const e=document.createElement('div');e.textContent=value??'';return e.innerHTML}
const cameraChoices={auto:'AI / Style',wide:'Toàn cảnh',medium:'Trung cảnh',close:'Cận cảnh',detail:'Đặc tả',pov:'Góc nhìn nhân vật',over_shoulder:'Qua vai',high:'Góc cao',low:'Góc thấp',rear:'Từ phía sau'};
function renderJobCamera(job){
 const disabled=['RUNNING','PROCESSING'].includes(job.status)?'disabled':'';
 const select=`<label>Góc máy <select data-job-camera="${Number(job.id)}" ${disabled}>${Object.entries(cameraChoices).map(([value,label])=>`<option value="${value}" ${(job.camera||'auto')===value?'selected':''}>${esc(label)}</option>`).join('')}</select></label>`;
 const images=(job.character_references||[]).map(ref=>`<img class="job-reference-image" src="/api/styles/reference-images/${encodeURIComponent(ref.image)}" alt="${esc(ref.character)}" title="${esc(ref.character)}">`).join('');
 return select+images;
}
function renderJobPrompt(prompt,narration){
 if(!narration)return esc(prompt);
 const original=`<strong>Lời dẫn gốc</strong>\n${esc(narration)}`;
 return narration===prompt?original:`${original}\n\n<strong>Prompt tạo ảnh</strong>\n${esc(prompt)}`;
}
function formatElapsed(value){const total=Math.max(0,Math.floor(Number(value)||0));const hours=Math.floor(total/3600);const minutes=Math.floor(total%3600/60);const seconds=total%60;return [hours,minutes,seconds].map(number=>String(number).padStart(2,'0')).join(':')}
function showPercent(id,value){
 const percent=Math.max(0,Math.min(100,Math.round(Number(value)||0)));
 const meter=$('#'+id);
 if(meter.tagName==='PROGRESS')meter.value=percent;
 else meter.setAttribute('aria-valuenow',percent);
 meter.parentElement.querySelector('.meter-value').textContent=percent+'%';
 return percent;
}
function readPreference(key){
 try{return localStorage.getItem(key)}catch{return null}
}
function writePreference(key,value){
 try{
  if(value===null)localStorage.removeItem(key);
  else localStorage.setItem(key,value);
 }catch{}
}
function readSavedOptions(key){
 try{return JSON.parse(readPreference(key))}catch{return null}
}
const videoEffectFields={
 zoom:$('#video-zoom'),zoom_seconds:$('#video-zoom-seconds'),
 entrance:$('#video-entrance'),entrance_seconds:$('#video-entrance-seconds')
};
const videoEffectsEnabled=$('#video-effects-enabled');
const videoEffectsKey='tool-video-effects';
function readVideoEffects(){
 return {
  enabled:videoEffectsEnabled.checked,
  ...Object.fromEntries(Object.entries(videoEffectFields).map(([key,field])=>[key,field.value]))
 };
}
function syncVideoEffects(){
 $('#video-effects').disabled=!videoEffectsEnabled.checked;
 videoEffectFields.zoom_seconds.disabled=videoEffectFields.zoom.value==='none';
 videoEffectFields.entrance_seconds.disabled=videoEffectFields.entrance.value==='none';
}
function videoEffectsValid(){
 return [videoEffectFields.zoom_seconds,videoEffectFields.entrance_seconds].every(field=>field.checkValidity());
}
const videoEffectsDialog=$('#video-effects-dialog');
let exportVideoEffects=readSavedOptions(videoEffectsKey)??{};
let commitVideoEffects;
function openVideoEffects(effects,onSave){
 videoEffectsEnabled.checked=effects.enabled??['zoom','entrance'].some(key=>effects[key]&&effects[key]!=='none');
 const defaults={zoom:'none',zoom_seconds:3,entrance:'none',entrance_seconds:0.5};
 for(const [key,field] of Object.entries(videoEffectFields))field.value=effects[key]??defaults[key];
 commitVideoEffects=onSave;
 syncVideoEffects();
 videoEffectsDialog.showModal();
}
for(const field of Object.values(videoEffectFields))field.addEventListener('change',syncVideoEffects);
videoEffectsEnabled.addEventListener('change',syncVideoEffects);
$('#video-effects-cancel').onclick=()=>videoEffectsDialog.close();
videoEffectsDialog.querySelector('form').onsubmit=async event=>{
 event.preventDefault();
 if(!videoEffectsValid())return;
 const submit=event.submitter;
 submit.disabled=true;
 try{
  if(await commitVideoEffects(readVideoEffects())!==false)videoEffectsDialog.close();
 }finally{submit.disabled=false}
};
document.querySelectorAll('.open-video-effects').forEach(button=>{
 button.onclick=()=>openVideoEffects(exportVideoEffects,effects=>{
  exportVideoEffects=effects;
  writePreference(videoEffectsKey,JSON.stringify(effects));
 });
});
function showPage(pageId){document.querySelectorAll('.page').forEach(el=>el.classList.toggle('active',el.id===pageId));document.querySelectorAll('.page-tab').forEach(el=>el.classList.toggle('active',el.dataset.page===pageId));writePreference('tool-page',pageId)}
document.querySelectorAll('.page-tab').forEach(button=>button.onclick=()=>showPage(button.dataset.page));showPage(readPreference('tool-page')||'audio-page');

function renderAccounts(){
 const perPrompt=Number(state.scheduler.images_per_prompt)||1;const total=state.jobs.length*perPrompt;
 const done=Math.min(total,state.jobs.reduce((sum,job)=>sum+(job.status==='DONE'?(job.results?.length||perPrompt):0),0));
 const generating=state.jobs.filter(job=>job.status==='RUNNING').length*perPrompt;
 const cleaning=state.jobs.filter(job=>job.status==='PROCESSING').length*perPrompt;
 const active=Math.min(Math.max(0,total-done),generating+cleaning);
 const donePercent=total?Math.round(done/total*100):0;const activePercent=total?Math.round(active/total*100):0;
 showPercent('image-meter',donePercent);
 $('#account-image-progress').textContent=`${done}/${total}`;
 $('#account-image-progress-bar').style.width=`${donePercent}%`;const activeBar=$('#account-image-active-bar');activeBar.style.width=`${activePercent}%`;const activeLabel=[generating&&`${generating} đang tạo`,cleaning&&`${cleaning} chờ/xóa logo`].filter(Boolean).join(' · ');$('#account-image-active-label').textContent=activeLabel;activeBar.title=activeLabel;
 const remaining=state.jobs.filter(job=>job.status==='WAITING'||job.status==='RETRY'||job.status==='RUNNING').length;
 $('#image-elapsed-time').textContent=`Thời gian ${formatElapsed(state.scheduler.elapsed_seconds)}`;
 const key=JSON.stringify([state.browsers,state.accounts.map(a=>[a.id,a.name,a.label,a.email,a.proxy_display,a.control_engine,a.desktop_mode,a.status,a.display_status,a.display_status_code,a.runtime_state,a.disabled,a.priority,a.browser_key,a.batch_completed,a.batch_failed,a.batch_startup_failed,a.batch_attempted]),done,active,total,remaining,state.scheduler.running]);
 if(key===accountsRenderKey)return;accountsRenderKey=key;
 const browserNames=Object.fromEntries(state.browsers.map(browser=>[browser.key,browser.name]));
 const rows=state.accounts.map((a,index)=>{const waiting=!a.batch_attempted&&a.runtime_state==='RESERVE';const runtime=a.runtime_state!=='STANDBY'?`<span class="status ${a.runtime_state}">${esc(waiting?'DỰ PHÒNG':a.runtime_state)}</span>`:'';const accountName=a.label||a.email||a.name;const identity=a.email&&a.email!==accountName?`<small title="${esc(a.email)}">${esc(a.email)}</small>`:'';const proxy=a.proxy_display||'Không dùng';const created=Number(a.batch_completed??0);const generationFailed=Number(a.batch_failed??0);const startupFailed=Number(a.batch_startup_failed??0);const failed=generationFailed+startupFailed;const failureDetail=startupFailed?`<small>${startupFailed} trước Generate</small>`:'';const displayStatus=a.display_status||a.status;const displayCode=a.display_status_code||a.status;return `<tr title="${esc(a.detail||'')}"><td class="account-index">${index+1}</td><td class="account-email" title="${esc(a.email||a.name)}"><strong>${esc(accountName)}</strong>${identity}</td><td>${esc(browserNames[a.browser_key]||a.browser_key||'Chrome')}</td><td class="account-proxy" title="${esc(proxy)}">${esc(proxy)}</td><td><span class="status ${displayCode}">${esc(displayStatus)}</span>${runtime}</td><td class="account-created"><strong>${created} ảnh</strong></td><td class="account-failed"><strong>${failed} lỗi</strong>${failureDetail}</td><td><div class="account-row-actions"><button data-action="open" data-id="${a.id}">Mở</button>${a.needs_check?`<button data-action="confirm-recovered" data-id="${a.id}" title="Xác nhận sau khi kiểm tra ảnh và xử lý cảnh báo">Đã xử lý</button>`:''}<button data-action="edit" data-id="${a.id}">Sửa</button><button class="${a.priority?'priority-active':'priority-button'}" data-action="toggle-priority" data-id="${a.id}">${a.priority?'Bỏ ưu tiên':'Ưu tiên'}</button><button class="${a.disabled?'resume-account':'stop-account'}" data-action="toggle-stop" data-id="${a.id}">${a.disabled?'Bỏ stop':'Stop'}</button><button class="danger" data-action="delete" data-id="${a.id}">Xóa</button></div></td></tr>`}).join('');
 $('#accounts').innerHTML=state.accounts.length?`<div class="account-table-wrap"><table class="account-table"><thead><tr><th>STT</th><th>Account / Gmail</th><th>Trình duyệt</th><th>Proxy</th><th>Trạng thái</th><th>Đã tạo lần này</th><th>Lỗi lần này</th><th>Thao tác</th></tr></thead><tbody>${rows}</tbody></table></div>`:'<div class="detail account-empty">Chưa có account. Bấm “Thêm account” để bắt đầu.</div>';
}

function render(){
 renderAccounts();
 const names=Object.fromEntries(state.accounts.map(a=>[a.id,a.name]));
 const projectKey=state.project?.root;
 if(projectKey!==redoProject){redoSelection.clear();redoProject=projectKey}
 const jobsByNumber=[...state.jobs].sort((first,second)=>first.id-second.id);
 const selectableIds=new Set(jobsByNumber.filter(job=>job.status==='DONE'&&(job.results?.length||job.result)).map(job=>job.id));
 for(const id of redoSelection)if(!selectableIds.has(id))redoSelection.delete(id);
 const narrationFor=job=>job.narration??state.project?.contents?.[job.id-1]??'';
 const nextJobsKey=JSON.stringify(jobsByNumber.map(j=>[j.id,j.prompt,narrationFor(j),j.character_references,j.camera,j.account_id,j.status,j.detail,j.result,j.results]));
 if(nextJobsKey!==jobsRenderKey){jobsRenderKey=nextJobsKey;$('#jobs').innerHTML=jobsByNumber.length?jobsByNumber.map(j=>{const resultCount=Array.isArray(j.results)&&j.results.length?j.results.length:(j.result?1:0);const failed=['FAILED','PENDING_AFTER_ACCOUNT_LIMIT'].includes(j.status);const accountName=names[j.account_id];const images=Array.from({length:resultCount},(_,index)=>{const url=`/api/jobs/${encodeURIComponent(j.id)}/images/${index}?v=${encodeURIComponent(j.results?.[index]||j.result||'')}`;return `<a class="job-image" href="${url}" target="_blank" rel="noopener" title="Mở ảnh ${index+1}"><img src="${url}" loading="lazy" alt="Kết quả prompt ${j.id}, ảnh ${index+1}"></a>`}).join('');return `<article class="job-card ${resultCount?'has-result':'no-result'}${failed?' job-failed':''}"><div class="job-card-index">#${j.id}</div><div class="job-card-main"><div class="job-card-head">${accountName?`<strong title="${esc(accountName)}">${esc(accountName)}</strong>`:''}${renderJobCamera(j)}</div><div class="job-prompt-scroll" tabindex="0">${renderJobPrompt(j.prompt,narrationFor(j))}</div><div class="job-detail">${esc(j.detail)}</div>${images?`<div class="job-image-results"><div class="job-images">${images}</div>${j.status==='DONE'?`<label class="job-redo-choice" title="Chọn tạo lại ảnh"><input type="checkbox" data-redo-id="${j.id}" aria-label="Chọn tạo lại ảnh prompt ${j.id}" ${redoSelection.has(j.id)?'checked':''}></label>`:''}</div>`:'<div class="job-images job-images-empty" aria-hidden="true"></div>'}</div></article>`}).join(''):'<div class="empty-cell">Chưa có prompt trong hàng đợi.</div>'}
 renderPromptProgress();
 const logoLimit=state.scheduler.logo_worker_limit;
 const logoSummary=logoLimit&&(state.scheduler.logo_cleanup||state.scheduler.logo_workers_active)
  ?` · Xóa logo ${state.scheduler.logo_workers_active}/${logoLimit} luồng`:'';
 $('#pool-summary').textContent=`Đang chạy ${state.scheduler.active_now||0}/${state.scheduler.active_threads??5} luồng Flow · dự phòng ${state.scheduler.standby_now||0}${logoSummary}`;
 const batchRunning=Boolean(state.scheduler.running),stopRequested=imageStopping||Boolean(state.scheduler.stop_requested);
 const finishingLogo=Boolean(state.scheduler.finishing_logo_after_stop);
 $('#start').disabled=Boolean(automaticAudioJob)||imageStarting||batchRunning||promptLoading||Boolean(state.prompt_progress?.active);
 renderRedoButton();
 $('#start').textContent=finishingLogo?'Đang hoàn tất xóa logo':stopRequested?'Đang dừng Flow':batchRunning?'Đang tạo ảnh':imageStarting?'Đang bắt đầu…':'Bắt đầu tạo ảnh';
 $('#load').disabled=Boolean(automaticAudioJob)||imageStarting||batchRunning||promptLoading||Boolean(state.prompt_progress?.active);
 $('#load-project').disabled=Boolean(automaticAudioJob);
 $('#stop').disabled=!batchRunning||stopRequested;$('#stop').textContent=finishingLogo?'Đã dừng Flow':stopRequested?'Đang dừng Flow…':'Dừng job';
 const log=$('#logs');
 log.closest('.log-panel').hidden=Boolean(automaticAudioJob);
 log.textContent=automaticAudioJob?'':state.logs.join('\n');
 log.scrollTop=log.scrollHeight;
 renderStyles();
 renderProject();
}
function renderStyles(){
 const selected=String(state.selected_style_id||0);
 $('#style-count').textContent=`${state.styles.length} style`;
 $('#style-list').innerHTML=state.styles.length?state.styles.map(style=>`<article class="style-item ${String(style.id)===selected?'selected':''}"><button class="style-select" data-style-action="select" data-id="${style.id}"><span>${esc(style.name)}${style.local?' <em class="local-style-tag">AI local</em>':''}</span><small>${String(style.id)===selected?'ĐANG DÙNG':'CHỌN STYLE'}</small></button><div class="style-item-actions"><button data-style-action="edit" data-id="${style.id}">Sửa</button><button class="danger" data-style-action="delete" data-id="${style.id}">Xóa</button></div></article>`).join(''):'<div class="detail">Chưa có style nào.</div>';
}
let localStyleMode=false,styleTurn=null;
function setStyleMode(local){
 localStyleMode=local;
 $('#style-card').classList.toggle('local-style-active',local);
 $('#toggle-style-mode').setAttribute('aria-pressed',String(local));
 $('#toggle-style-mode').textContent=local?'Chuyển style · AI local':'Chuyển style';
 $('#style-content-label').hidden=local;
 $('#style-content').hidden=local;
 $('#local-style-fields').hidden=!local;
}
async function flipStyleMode(){
 if(styleTurn)return;
 const card=$('#style-card');
 const local=!localStyleMode;
 if(!card.animate||window.matchMedia('(prefers-reduced-motion: reduce)').matches){
  setStyleMode(local);
  return;
 }
 const sign=local?1:-1;
 const turn=card.animate(
  [{transform:'perspective(1200px) rotateY(0deg)'},{transform:`perspective(1200px) rotateY(${90*sign}deg)`}],
  {duration:180,easing:'ease-in',fill:'forwards'}
 );
 styleTurn=turn;
 try{
  await turn.finished;
  setStyleMode(local);
  turn.cancel();
  styleTurn=card.animate(
   [{transform:`perspective(1200px) rotateY(${-90*sign}deg)`},{transform:'perspective(1200px) rotateY(0deg)'}],
   {duration:220,easing:'ease-out'}
  );
  await styleTurn.finished;
 }catch(error){
  if(error.name!=='AbortError')throw error;
 }finally{
  styleTurn=null;
 }
}
const characterReferenceImages=new WeakMap();
const characterReferenceUploads=new Set();
function renderCharacterImages(row){
 const images=characterReferenceImages.get(row);
 row.querySelector('[data-character-images]').innerHTML=images.map(image=>
  `<figure><img src="/api/styles/reference-images/${encodeURIComponent(image)}" alt="Ảnh tham chiếu nhân vật"><button type="button" data-remove-reference="${esc(image)}" aria-label="Bỏ ảnh tham chiếu">×</button></figure>`).join('');
}
function addStyleCharacter(main,character={}){
 const row=document.createElement('fieldset');
 row.className='local-style-character';
 const label=main?'Nhân vật chính':'Nhân vật phụ';
 row.innerHTML=`<legend>${label}</legend>
  <input type="text" data-character-name aria-label="Tên ${label.toLowerCase()}" placeholder="Tên hoặc cách gọi">
  <textarea data-character-description aria-label="Mô tả ${label.toLowerCase()}" placeholder="Ngoại hình, trang phục, đặc điểm nhận diện"></textarea>
  <label class="character-image-picker">Ảnh tham chiếu (tối đa 4 ảnh)<input type="file" accept="image/png,image/jpeg,image/webp" multiple data-character-upload></label>
  <div class="character-reference-images" data-character-images></div>
  <span class="detail" data-character-upload-status role="status"></span>
  ${main?'':'<button type="button" class="danger" data-remove-character>Xóa nhân vật</button>'}`;
 const name=row.querySelector('[data-character-name]');
 name.value=character.name||'';
 row.querySelector('[data-character-description]').value=character.description||'';
 characterReferenceImages.set(row,[...(character.reference_images||[])]);
 renderCharacterImages(row);
 row.querySelector('[data-remove-character]')?.addEventListener('click',()=>row.remove());
 row.querySelector('[data-character-images]').onclick=event=>{
  const button=event.target.closest('[data-remove-reference]');
  if(!button)return;
  characterReferenceImages.set(row,characterReferenceImages.get(row).filter(image=>image!==button.dataset.removeReference));
  renderCharacterImages(row);
 };
 row.querySelector('[data-character-upload]').onchange=async event=>{
  const field=event.currentTarget, files=[...field.files];
  const status=row.querySelector('[data-character-upload-status]');
  if(characterReferenceImages.get(row).length+files.length>4){
   status.textContent='Mỗi nhân vật tối đa 4 ảnh.';field.value='';return;
  }
  field.disabled=true;
  const work=(async()=>{
   for(const file of files){
    status.textContent='Đang lưu ảnh tham chiếu…';
    const body=new FormData();body.append('image',file);
    const response=await fetch('/api/styles/reference-images',{method:'POST',body});
    const result=await response.json();
    if(!response.ok)throw new Error(result.error||'Không lưu được ảnh');
    characterReferenceImages.set(row,[...new Set([...characterReferenceImages.get(row),result.image])]);
    renderCharacterImages(row);
   }
   status.textContent='Đã tải ảnh. Bấm Lưu Style để lưu cùng nhân vật.';
  })();
  characterReferenceUploads.add(work);
  try{await work}catch(error){status.textContent=error.message;toast(error.message)}
  finally{characterReferenceUploads.delete(work);field.disabled=false;field.value=''}
 };
 $('#local-style-characters').append(row);
 return name;
}
function fillLocalStyle(local){
 $('#local-style-camera').value=local?.camera||'auto';
 $('#local-style-guide').value=local?.guide??[
  local?.setting&&`Phong cảnh: ${local.setting}`,
  local?.art_style&&`Phong cách vẽ: ${local.art_style}`,
  local?.details&&`Chi tiết hình ảnh: ${local.details}`
 ].filter(Boolean).join('\n');
 $('#local-style-characters').replaceChildren();
 const characters=local?.characters||[];
 addStyleCharacter(true,characters.find(character=>character.slot===0));
 characters.filter(character=>character.slot!==0).forEach(character=>addStyleCharacter(false,character));
}
function readLocalStyle(){
 return {
  guide:$('#local-style-guide').value,
  camera:$('#local-style-camera').value,
  characters:Array.from(document.querySelectorAll('.local-style-character'),row=>({
   name:row.querySelector('[data-character-name]').value,
   description:row.querySelector('[data-character-description]').value,
   reference_images:characterReferenceImages.get(row)||[]
  }))
 };
}
function clearStyleEditor(){
 styleTurn?.cancel();
 setStyleMode(false);
 fillLocalStyle();
 $('#style-id').value='';
 $('#style-name').value='';
 $('#style-content').value='';
 $('#style-edit-mode').textContent='Đang tạo style mới';
 $('#save-style').textContent='Lưu Style mới';
 $('#style-name').focus();
}
function editStyle(id){
 const style=state.styles.find(item=>String(item.id)===String(id));
 if(!style)return;
 styleTurn?.cancel();
 setStyleMode(Boolean(style.local));
 fillLocalStyle(style.local);
 $('#style-id').value=style.id;
 $('#style-name').value=style.name;
 $('#style-content').value=style.local?'':style.content;
 $('#style-edit-mode').textContent=`Đang sửa: ${style.name}`;
 $('#save-style').textContent='Cập nhật Style';
}
function renderPromptProgress(){
 const progress=state.prompt_progress;
 const pending=promptLoading||Boolean(progress?.active);
 const total=progress?.active?progress.total:pending?0:state.jobs.length;
 const completed=progress?.active?progress.completed:pending?0:total;
 const counter=$('#progress');
 if((pending&&!promptWasPending)||completed<promptCount||(!pending&&!promptWasPending&&completed!==promptTarget)){
  clearTimeout(promptCountTimer);
  promptCountTimer=null;
  promptCount=pending&&!promptWasPending?0:completed;
 }
 promptWasPending=pending;
 promptTarget=completed;
 counter.textContent=`${promptCount}/${total} prompt`;
 counter.classList.toggle('prompt-complete',!pending&&total>0&&promptCount===total);
 if(promptCountTimer===null&&promptCount<promptTarget){
  const stepDelay=Math.max(20,Math.min(90,1200/(promptTarget-promptCount)));
  promptCountTimer=setTimeout(()=>{
   promptCountTimer=null;
   promptCount+=1;
   renderPromptProgress();
  },stepDelay);
 }
}
function renderProject(){
 const project=state.project||{};if(project.loaded&&project.root!==promptProjectRoot&&Array.isArray(project.contents)){promptProjectRoot=project.root;$('#prompts').value=project.contents.join('\n')}
 const allDone=state.jobs.length>0&&state.jobs.every(job=>job.status==='DONE');
 const running=Boolean(project.video_running||videoExportStarting);
 const completed=!running&&!imageStarting&&project.video_status==='Đã xuất video';
 const progress=videoExportStarting&&!project.video_running?0:Math.min(99,Number(project.video_progress)||0);
 const button=$('#export-video');
 button.disabled=Boolean(automaticAudioJob)||!project.loaded||!allDone||running||imageStarting||Boolean(state.scheduler?.running);
 const videoMeter=$('#video-meter');
 videoMeter.parentElement.hidden=!running&&!completed;
 showPercent('video-meter',completed?100:progress);
 button.classList.toggle('export-video-done',completed);
 button.textContent=running?`Đang xuất video: ${progress}%`:completed?'Xuất video xong':'Xuất Video';
}
const audioOptionIds=['audio-txt','audio-srt','audio-media','audio-voice-job-id','project-name','project-parent','limit-enabled','max-words','audio-language'];
const audioOptionsKey='tool-audio-options';
const savedAudioOptions=readSavedOptions(audioOptionsKey);
const audioSourceIds=audioOptionIds.slice(0,6);
let manualAudioSource=null, automaticAudioJob=null;
function scopeProjectViews(){
 const root=automaticAudioJob?.project_root;
 const belongsToJob=snapshot=>Boolean(root&&snapshot?.project_root===root);
 audioState=!automaticAudioJob?audioSnapshot
  :belongsToJob(audioSnapshot.automatic)?audioSnapshot.automatic
  :belongsToJob(audioSnapshot)?{...audioSnapshot,editable:false}:emptyAudioState;
 if(!automaticAudioJob||root&&imageSnapshot.project?.root===root){
  state=imageSnapshot;
 }else{
  state={...imageSnapshot,jobs:[],logs:[],project:{loaded:false},prompt_progress:null,
   scheduler:{...imageSnapshot.scheduler,running:false,elapsed_seconds:0,stop_requested:false,finishing_logo_after_stop:false}};
  promptProjectRoot='';
  $('#prompts').value='';
 }
}
function saveAudioOptions(){
 const options=Object.fromEntries(audioOptionIds.map(id=>{
  const field=$('#'+id);
  return [id,manualAudioSource?.[id]??(field.type==='checkbox'?field.checked:field.value)];
 }));
 writePreference(audioOptionsKey,JSON.stringify(options));
}
for(const id of audioOptionIds){
 const field=$('#'+id), saved=savedAudioOptions?.[id];
 if(field.type==='checkbox'){
  if(typeof saved==='boolean')field.checked=saved;
 }else if(typeof saved==='string'&&(field.tagName!=='SELECT'||Array.from(field.options).some(option=>option.value===saved))){
  field.value=saved;
 }
 field.addEventListener('input',saveAudioOptions);
}
function txtProjectName(path=$('#audio-txt').value){return path.split(/[\\/]/).pop().replace(/\.txt$/i,'')}
if(!$('#project-name').value.trim())$('#project-name').value=txtProjectName();
function updateProjectPreview(){
 const name=$('#project-name').value.trim()||txtProjectName()||'Tên dự án';
 const parent=$('#project-parent').value.trim()||'Downloads / TOOL V1 RING';
 $('#audio-output').textContent=automaticAudioJob?.project_root||parent+' / '+name;
}
function fillAudioInputs(job, voiceJobId=''){
 const root=job.project_root??'';
 const separator=Math.max(root.lastIndexOf('/'),root.lastIndexOf('\\'));
 $('#audio-txt').value=job.txt_path??'';
 $('#audio-srt').value=job.srt_path??'';
 $('#audio-media').value=job.media_path??'';
 $('#audio-voice-job-id').value=voiceJobId;
 $('#project-name').value=root?root.slice(separator+1):txtProjectName(job.txt_path);
 $('#project-parent').value=root?root.slice(0,separator+1):(job.options?.output??'');
 updateProjectPreview();
}
function showAutomaticAudioInputs(job){
 if(!job&&!manualAudioSource)return;
 const changed=automaticAudioJob?.id!==job?.id||automaticAudioJob?.project_root!==job?.project_root;
 automaticAudioJob=job;
 if(job){
  manualAudioSource??=Object.fromEntries(audioSourceIds.map(id=>[id,$('#'+id).value]));
  fillAudioInputs(job);
 }else{
  for(const [id,value] of Object.entries(manualAudioSource))$('#'+id).value=value;
  manualAudioSource=null;
 }
 $('#audio-source-fields').inert=Boolean(job);
 $('#audio-source-description').textContent=job?`Tạo nhanh · ${job.name}`:'Chọn ba file nguồn trên máy tính';
 scopeProjectViews();
 if(changed)render();
 renderAudio();
}
function renderAudio(){
 if(!automaticAudioJob&&!renderAudio.inputsRestored&&audioState.input_paths){const paths=audioState.input_paths;for(const [kind,id] of [['txt','audio-txt'],['srt','audio-srt'],['media','audio-media']]){if(!Object.hasOwn(savedAudioOptions??{},id)&&!$('#'+id).value&&paths[kind])$('#'+id).value=paths[kind]}if(!$('#project-name').value.trim())$('#project-name').value=txtProjectName();renderAudio.inputsRestored=true;updateProjectPreview()}
 const percent=showPercent('audio-meter',audioState.total?audioState.progress/audioState.total*100:0);
 $('#audio-progress-bar').style.width=`${percent}%`;$('#audio-status').textContent=`Trạng thái: ${audioState.status}`;
 $('#audio-running-badge').textContent=audioState.running?'ĐANG XỬ LÝ':'SẴN SÀNG';$('#audio-running-badge').classList.toggle('running',audioState.running);
 $('#start-audio').disabled=Boolean(automaticAudioJob)||audioState.running;$('#stop-audio').disabled=Boolean(automaticAudioJob)||!audioState.running;
 if(!automaticAudioJob&&audioState.running&&audioState.project_root){$('#audio-output').textContent=audioState.project_root}else{updateProjectPreview()}
 const warning=$('#audio-warning');warning.hidden=!audioState.warning;warning.textContent=audioState.warning||'';
 $('#audio-count').textContent=audioState.total?`${audioState.progress}/${audioState.total} đoạn đã xử lý`:'Chưa có kết quả';
 const resultsKey=JSON.stringify([audioState.project_root,audioState.editable,audioState.results]);
 if(resultsKey!==renderAudio.resultsKey){
  renderAudio.resultsKey=resultsKey;
  $('#audio-results').innerHTML=audioState.results.length?audioState.results.map(row=>`<tr>
   <td class="audio-segment-index">${Number(row.id)}</td>
   <td class="nowrap">${esc(row.time)}</td>
   <td class="audio-segment-copy">${esc(row.content)}</td>
   <td class="audio-segment-path">${esc(row.file)}</td>
   <td><span class="job-status ${esc(row.status)}">${esc(row.detail)}</span></td>
   <td><button type="button" data-audio-segment="${Number(row.id)}" ${audioState.editable?'':'disabled'}>Sửa lời</button></td>
  </tr>`).join(''):'<tr><td colspan="6" class="empty-cell">Kết quả sẽ xuất hiện tại đây khi bắt đầu xử lý.</td></tr>';
 }
}
async function refresh(){
 const request=++refreshRequest;
 const settingsVersion=schedulerSettingsVersion;
 const logoVersion=logoToggleVersion;
 try{
  const [image,audio]=await Promise.all([api('/api/state'),api('/api/audio/state')]);
  if(request<appliedRefreshRequest)return;
  appliedRefreshRequest=request;
  imageSnapshot=image;audioSnapshot=audio;
  scopeProjectViews();
  if(settingsVersion===schedulerSettingsVersion)applySchedulerSettings(state.scheduler);
  if(!logoToggleSaving&&logoVersion===logoToggleVersion)renderLogoToggle(state.scheduler.logo_cleanup===true);
  $('#connection').textContent=state.scheduler.runtime_version?`Đã kết nối · ${state.scheduler.runtime_version}`:'Bản cũ — mở lại tool';
  $('#connection').classList.add('online');
  render();renderAudio();autoSaveSchedulerSettings();
 }catch(e){if(request>=appliedRefreshRequest){$('#connection').textContent='Mất kết nối';$('#connection').classList.remove('online')}}
}

document.querySelectorAll('.pick-file').forEach(button=>{
 button.onclick=async()=>{
  button.disabled=true;
  button.setAttribute('aria-busy','true');
  try{
   const result=await api(`/api/picker/${button.dataset.kind}`);
   if(!result.path||automaticAudioJob)return;
   $('#'+button.dataset.target).value=result.path;
   if(button.dataset.kind==='txt')$('#project-name').value=txtProjectName();
   saveAudioOptions();
   updateProjectPreview();
  }catch(e){toast(e.message)}
  finally{
   button.removeAttribute('aria-busy');
   button.disabled=false;
  }
 };
});
$('#project-name').oninput=updateProjectPreview;
$('#auto-project-name').onclick=()=>{const name=txtProjectName();if(!name){toast('Hãy chọn file TXT trước');return}$('#project-name').value=name;saveAudioOptions();updateProjectPreview()};
$('#start-audio').onclick=async()=>{try{const payload={txt_path:$('#audio-txt').value,srt_path:$('#audio-srt').value,media_path:$('#audio-media').value,voice_job_id:$('#audio-voice-job-id').value,project_name:$('#project-name').value,project_parent:$('#project-parent').value,max_words:Number($('#max-words').value),limit_enabled:$('#limit-enabled').checked,language:$('#audio-language').value};const result=await api('/api/audio/start',{method:'POST',body:JSON.stringify(payload)});audioState.output_dir=result.output_dir;audioState.project_root=result.project_root;saveAudioOptions();await refresh();toast('Đã tạo dự án và bắt đầu tách audio')}catch(e){toast(e.message)}};
$('#stop-audio').onclick=async()=>{try{await api('/api/audio/stop',{method:'POST',body:'{}'});toast('Đã gửi yêu cầu dừng')}catch(e){toast(e.message)}};
$('#open-audio-folder').onclick=async()=>{const path=automaticAudioJob?automaticAudioJob.project_root:(audioState.running&&audioState.project_root)||state.project?.root||audioState.project_root||audioState.output_dir;if(!path){toast('Chưa có thư mục dự án');return}try{await api('/api/audio/open-folder',{method:'POST',body:JSON.stringify({path})})}catch(e){toast(e.message)}};

$('#new-style').onclick=clearStyleEditor;
$('#toggle-style-mode').onclick=flipStyleMode;
$('#add-style-character').onclick=()=>addStyleCharacter(false).focus();
fillLocalStyle();
$('#save-style').onclick=async()=>{
 if(styleTurn)return;
 const button=$('#save-style');
 button.disabled=true;
 try{
  await Promise.all(characterReferenceUploads);
  const payload={id:Number($('#style-id').value)||0,name:$('#style-name').value,content:$('#style-content').value};
  if(localStyleMode)payload.local=readLocalStyle();
  await api('/api/styles',{method:'POST',body:JSON.stringify(payload)});
  await refresh();
  clearStyleEditor();
  toast(payload.id?'Đã cập nhật style':'Đã lưu và chọn style');
 }catch(error){toast(error.message)}
 finally{button.disabled=false}
};
$('#style-list').onclick=async e=>{const button=e.target.closest('button[data-style-action]');if(!button)return;const id=Number(button.dataset.id);const style=state.styles.find(item=>Number(item.id)===id);if(button.dataset.styleAction==='edit'){editStyle(id);return}if(button.dataset.styleAction==='select'){try{await api('/api/styles/select',{method:'POST',body:JSON.stringify({id})});await refresh();editStyle(id);toast(`Đang dùng và chỉnh sửa style: ${style?.name||''}`)}catch(error){toast(error.message)}return}if(button.dataset.styleAction==='delete'){if(!confirm(`Xóa style “${style?.name||''}”?`))return;try{await api(`/api/styles/${id}`,{method:'DELETE'});if(String($('#style-id').value)===String(id))clearStyleEditor();await refresh();toast('Đã xóa style')}catch(error){toast(error.message)}}};
$('#load-project').onclick=async()=>{const button=$('#load-project');button.disabled=true;button.textContent='Đang chọn file...';try{const picked=await api('/api/picker/project');if(!picked.path)return;button.textContent='Đang nạp dự án...';const result=await api('/api/project/load',{method:'POST',body:JSON.stringify({path:picked.path})});$('#prompts').value=(result.contents||[]).join('\n');showPage('image-page');await refresh();toast(`Đã nạp dự án: ${result.completed}/${result.total} ảnh đã tạo`)}catch(e){toast(e.message)}finally{button.disabled=false;button.textContent='Nạp dự án Prompt'}};
$('#export-video').onclick=async()=>{
 const button=$('#export-video');
 if(button.disabled)return;
 videoExportStarting=true;
 renderProject();
 try{
  await api('/api/project/export-video',{method:'POST',body:JSON.stringify({effects:exportVideoEffects})});
  toast('Đã bắt đầu xuất video_final.mp4');
 }catch(e){toast(e.message)}
 finally{videoExportStarting=false;await refresh()}
};

const schedulerFields={
 allow_locked_profile_clone:['profile-clone',true],
 active_threads:['active-threads',5],
 prompt_threads:['prompt-threads',2],
 logo_cleanup_threads:['logo-cleanup-threads',1],
 flow_model:['flow-model','auto'],
 aspect_ratio:['aspect-ratio','auto'],
 images_per_prompt:['images-per-prompt',1],
 browser_run_mode:['browser-run-mode','hidden_desktop'],
 submit_gap:['submit-gap','5'],
};
const schedulerOptionsKey='tool-pending-scheduler-fields';
const pendingSchedulerSettings=readSavedOptions(schedulerOptionsKey)??{};
let schedulerAutoSaveRequested=Object.keys(pendingSchedulerSettings).length>0;
let schedulerSettingsVersion=0;
let schedulerSaveQueue=Promise.resolve();
const logoToggle=$('#logo-cleanup');
let logoToggleVersion=0;
let logoToggleSaving=false;
function renderLogoToggle(enabled){
 if(!logoToggle)return;
 logoToggle.setAttribute('aria-pressed',String(enabled));
 logoToggle.textContent=enabled?'Bật xóa logo':'Tắt xóa logo';
 logoToggle.disabled=false;
}
logoToggle?.addEventListener('click',async()=>{
 const enabled=logoToggle.getAttribute('aria-pressed')!=='true';
 logoToggleVersion++;
 logoToggleSaving=true;
 logoToggle.disabled=true;
 try{
  const result=await api('/api/logo-cleanup',{method:'POST',body:JSON.stringify({enabled})});
  renderLogoToggle(result.enabled);
 }catch(error){toast(error.message)}
 finally{
  logoToggleVersion++;
  logoToggleSaving=false;
  logoToggle.disabled=false;
 }
});
function applySchedulerSettings(settings,confirmedKey){
 for(const [key,[id,fallback]] of Object.entries(schedulerFields)){
  const field=$('#'+id);
  if(!field)continue;
  if(document.activeElement!==field||key===confirmedKey)field.value=String(pendingSchedulerSettings[key]??settings[key]??fallback);
 }
}
function storePendingSchedulerSettings(){
 writePreference(schedulerOptionsKey,Object.keys(pendingSchedulerSettings).length?JSON.stringify(pendingSchedulerSettings):null);
}
function persistSchedulerSettings(){
 schedulerAutoSaveRequested=false;
 const save=schedulerSaveQueue.then(async()=>{
  let failure;
  for(const [key,value] of Object.entries(pendingSchedulerSettings)){
   if(pendingSchedulerSettings[key]!==value)continue;
   try{
    const result=await api('/api/settings',{method:'POST',body:JSON.stringify({[key]:value}),keepalive:true});
    if(pendingSchedulerSettings[key]===value)delete pendingSchedulerSettings[key];
    schedulerSettingsVersion++;
    storePendingSchedulerSettings();
    applySchedulerSettings(result.scheduler);
   }catch(error){
    failure??=error;
    const rejected=error.status>=400&&error.status<500;
    if(!rejected)schedulerAutoSaveRequested=true;
    if(rejected&&pendingSchedulerSettings[key]===value){
     delete pendingSchedulerSettings[key];
     storePendingSchedulerSettings();
     applySchedulerSettings(state.scheduler,key);
    }
   }
  }
  if(failure)throw failure;
 });
 schedulerSaveQueue=save.catch(()=>{});
 return save;
}
function autoSaveSchedulerSettings(){
 if(schedulerAutoSaveRequested){
  persistSchedulerSettings().catch(error=>toast(error.message));
 }
}
applySchedulerSettings({});
for(const [key,[id]] of Object.entries(schedulerFields)){
 const field=$('#'+id);
 if(!field)continue;
 field.addEventListener('change',()=>{
  if(!field.value.trim()||!field.checkValidity()){
   field.value=String(pendingSchedulerSettings[key]??state.scheduler[key]??schedulerFields[key][1]);
   field.reportValidity();
   return;
  }
  pendingSchedulerSettings[key]=key==='allow_locked_profile_clone'?field.value==='true':field.value;
  schedulerSettingsVersion++;
  storePendingSchedulerSettings();
  persistSchedulerSettings().catch(error=>toast(error.message));
 });
}
$('#add-account').onclick=()=>openAccountEditor();
$('#refresh-all').onclick=async()=>{const button=$('#refresh-all');button.disabled=true;button.textContent='Đang xóa lỗi...';try{const result=await api('/api/accounts/refresh-all',{method:'POST',body:'{}'});accountsRenderKey='';await refresh();toast(`Đã xóa lỗi và thời gian nghỉ cho ${result.refreshed}/${result.total} account`)}catch(e){toast(e.message)}finally{button.disabled=false;button.textContent='Refresh All'}};
function openAccountEditor(account=null){const select=$('#edit-account-browser');select.innerHTML=state.browsers.map(browser=>`<option value="${esc(browser.key)}" ${browser.installed?'':'disabled'}>${esc(browser.name)}${browser.installed?'':' (chưa cài)'}</option>`).join('');$('#edit-account-id').value=account?.id||'';$('#edit-account-label').value=account?.label||'';$('#edit-account-email').value=account?.email||'';$('#edit-account-proxy').value=account?.proxy||'';$('#edit-account-proxy-username').value=account?.proxy_username||'';const password=$('#edit-account-proxy-password');password.value='';password.placeholder=account?.proxy_password_saved?'Mật khẩu đã lưu — để trống nếu không đổi':'Nhập một lần';select.value=account?.browser_key||state.browsers.find(browser=>browser.installed)?.key||'chrome';$('#account-editor-title').textContent=account?'Sửa Flow':'Thêm account';$('#save-account-open').textContent=account?'Lưu + Mở Flow':'Tạo + Mở đăng nhập';const proxyActions=$('#edit-account-proxy-actions');if(proxyActions){proxyActions.hidden=!account;$('#clear-account-proxy-status').textContent=''}$('#account-editor').showModal();setTimeout(()=>$('#edit-account-label').focus(),0)}
$('#accounts').onclick=async e=>{const b=e.target.closest('button[data-action]');if(!b)return;const account=state.accounts.find(a=>String(a.id)===b.dataset.id);if(b.dataset.action==='edit'){openAccountEditor(account);return}if(b.dataset.action==='confirm-recovered'&&!confirm('Bạn đã kiểm tra ảnh và xử lý cảnh báo trong Flow?'))return;if(b.dataset.action==='delete'&&!confirm(`Xóa ${account?.name||'account này'}? Dữ liệu đăng nhập và hồ sơ trình duyệt cục bộ cũng sẽ bị xóa.`))return;b.disabled=true;try{if(b.dataset.action==='delete'){await api(`/api/accounts/${b.dataset.id}`,{method:'DELETE'})}else{const result=await api(`/api/accounts/${b.dataset.id}/${b.dataset.action}`,{method:'POST',body:'{}'});if(b.dataset.action==='open')toast('Đã mở Flow trên Taskbar');if(b.dataset.action==='toggle-stop')toast(result.account.disabled?'Đã Stop account':'Đã bỏ Stop; account sẽ hoạt động từ batch tiếp theo');if(b.dataset.action==='toggle-priority')toast(result.account.priority?'Đã đặt account ưu tiên':'Đã chuyển về chế độ bình thường')}accountsRenderKey='';await refresh()}catch(e){toast(e.message)}finally{b.disabled=false}};
async function saveAccountEditor(openAfter=false){const save=$('#save-account-edit'),saveOpen=$('#save-account-open');const clearProxy=$('#clear-account-proxy');save.disabled=saveOpen.disabled=true;if(clearProxy)clearProxy.disabled=true;try{const id=$('#edit-account-id').value;const payload={label:$('#edit-account-label').value.trim(),email:$('#edit-account-email').value.trim(),browser_key:$('#edit-account-browser').value,proxy:$('#edit-account-proxy').value.trim(),proxy_username:$('#edit-account-proxy-username').value.trim(),proxy_password:$('#edit-account-proxy-password').value};const result=await api(id?`/api/accounts/${id}`:'/api/accounts',{method:id?'PATCH':'POST',body:JSON.stringify(payload)});$('#account-editor').close();accountsRenderKey='';await refresh();if(openAfter){toast(payload.proxy?'Đã lưu account, đang mở Flow qua proxy…':'Đã lưu account, đang mở Flow bằng kết nối trực tiếp…');await api(`/api/accounts/${result.account.id}/open`,{method:'POST',body:'{}'});accountsRenderKey='';await refresh()}else toast(id?'Đã cập nhật account':'Đã tạo account')}catch(error){toast(error.message)}finally{save.disabled=saveOpen.disabled=false;if(clearProxy)clearProxy.disabled=false}}
$('#clear-account-proxy')?.addEventListener('click',()=>{
 for(const id of ['proxy','proxy-username','proxy-password']) $('#edit-account-'+id).value='';
 $('#edit-account-proxy-password').placeholder='Nhập một lần';
 $('#clear-account-proxy-status').textContent='Bấm Lưu để dùng kết nối trực tiếp.';
});
$('#edit-account-proxy').oninput=()=>{const status=$('#clear-account-proxy-status');if(status)status.textContent=''};
$('#save-account-edit').onclick=()=>saveAccountEditor(false);
$('#save-account-open').onclick=()=>saveAccountEditor(true);
$('#load').onclick=async()=>{
 const button=$('#load');if(button.disabled)return;
 promptLoading=true;
 button.disabled=true;
 button.textContent='Đang tạo prompt…';
 $('#start').disabled=true;
 renderPromptProgress();
 try{
  await persistSchedulerSettings();
  const styleId=Number(state.selected_style_id||0);
  const result=await api('/api/jobs/load',{method:'POST',body:JSON.stringify({prompts:$('#prompts').value,style_id:styleId,reset_images:true})});
  toast(`Đã nạp ${result.count} prompt. Bấm Bắt đầu tạo ảnh để chạy.`);
 }catch(e){toast(e.message)}finally{
  promptLoading=false;
  await refresh();
  render();
  button.textContent='Tạo Prompt';
 }
};
function renderRedoButton(){
 const count=redoSelection.size;
 const button=$('#redo-images');
 if(!button)return;
 button.disabled=Boolean(automaticAudioJob)||!count||imageStarting||promptLoading||Boolean(state.prompt_progress?.active||state.scheduler.running||state.project?.video_running);
 button.textContent=count?`Tạo lại ảnh (${count})`:'Tạo lại ảnh';
}
$('#jobs').addEventListener('change',async event=>{
 const field=event.target.closest('select[data-job-camera]');
 if(!field)return;
 field.disabled=true;
 try{
  await api(`/api/jobs/${field.dataset.jobCamera}/camera`,{method:'PATCH',body:JSON.stringify({camera:field.value})});
  jobsRenderKey='';
  await refresh();
 }catch(error){toast(error.message);await refresh()}
 finally{field.disabled=false}
});
$('#jobs').addEventListener('change',event=>{
 const input=event.target.closest('input[data-redo-id]');
 if(!input)return;
 const id=Number(input.dataset.redoId);
 if(input.checked)redoSelection.add(id);
 else redoSelection.delete(id);
 renderRedoButton();
});
async function startImages(selectedIds=null){
 const button=$(selectedIds?'#redo-images':'#start');
 if(button.disabled||imageStarting)return;
 imageStarting=true;
 render();
 try{
  await persistSchedulerSettings();
  await api('/api/jobs/start',{method:'POST',body:JSON.stringify(selectedIds?{job_ids:selectedIds}:{})});
  redoSelection.clear();
  jobsRenderKey='';
  await refresh();
 }catch(e){toast(e.message);await refresh()}finally{
  imageStarting=false;
  render();
 }
}
$('#start').onclick=()=>startImages();
$('#redo-images')?.addEventListener('click',()=>startImages([...redoSelection]));
$('#stop').onclick=async()=>{
 if($('#stop').disabled)return;
 imageStopping=true;
 render();
 try{
  await api('/api/jobs/stop',{method:'POST',body:'{}'});
  toast('Đã nhận lệnh dừng. Tool sẽ lưu các ảnh đã tải về.');
  await refresh();
 }catch(e){toast(e.message)}
 finally{imageStopping=false;render()}
};
updateProjectPreview();renderAudio();refresh();setInterval(refresh,1500);
