(()=>{
 const post=(path,payload)=>api(path,{method:'POST',body:JSON.stringify(payload)});
 const stageLabels={waiting:'Chờ tạo giọng',voice:'Tạo giọng và SRT',split:'Tách audio',prompt:'Tạo prompt',image:'Tạo ảnh',video:'Xuất video',done:'Hoàn tất'};
 let voices=[], workflow=null, selectedManual=null, transfer=null, previewUrl=null;
 let refreshVersion=0, appliedRefreshVersion=0, favoritesSaving=false, settingsQueue=Promise.resolve();
 let catalogKey='', queueKey='', languageIndex=null, queueSaves=0;
 let segmentEdit=null, segmentVoiceKey='', segmentSaving=false;
 let automaticStarting=false;
 let automaticStopPending=false;
 let manualVoiceInput=null;
 let voiceThreadsSave=null, voiceThreadsVersion=0;

 function settings(payload){
  const save=settingsQueue.then(()=>post('/api/voice/settings',payload));
  settingsQueue=save.catch(()=>{});
  return save;
 }

 function selectLanguage(index, moveFocus=false){
  languageIndex=index;
  for(const tab of $('#voice-languages').children){
   const active=Number(tab.dataset.languageIndex)===index;
   tab.setAttribute('aria-selected',active);
   tab.tabIndex=active?0:-1;
   document.getElementById(tab.getAttribute('aria-controls')).hidden=!active;
   if(active&&moveFocus)tab.focus();
  }
 }

 const attr=value=>esc(value).replaceAll('"','&quot;');

 function groupVoices(favorites){
  const groups=new Map();
  for(const voice of voices){
   if(!groups.has(voice.language))groups.set(voice.language,[]);
   groups.get(voice.language).push(voice);
  }
  for(const group of groups.values()){
   group.sort((a,b)=>Number(favorites.has(b.id))-Number(favorites.has(a.id)));
  }
  return groups;
 }

 function favoriteButton(voice,favorite){
  return `<button type="button" data-favorite="${attr(voice.id)}" aria-pressed="${favorite}" aria-label="Ưu tiên ${attr(voice.name)}">${favorite?'★':'☆'}</button>`;
 }

 async function toggleFavorite(id){
  if(favoritesSaving)return;
  favoritesSaving=true;
  try{
   const selected=new Set(workflow.favorites);
   if(selected.has(id))selected.delete(id);else selected.add(id);
   await settings({favorites:[...selected]});
   await refreshVoice();
  }catch(error){toast(error.message)}
  finally{favoritesSaving=false;render()}
 }

 function renderCatalog(groups,favorites){
  const key=JSON.stringify([workflow.voice,workflow.favorites,voices.length]);
  if(key===catalogKey)return;
  catalogKey=key;
  const languages=[...groups.keys()];
  const selectedLanguage=voices.find(voice=>voice.id===workflow.voice)?.language;
  const activeIndex=languageIndex??Math.max(0,languages.indexOf(selectedLanguage));
  const tabs=$('#voice-languages');
  if(!tabs.childElementCount){
   tabs.innerHTML=languages.map((language,index)=>
    `<button type="button" role="tab" id="voice-tab-${index}" data-language-index="${index}" aria-controls="voice-panel-${index}">${esc(language)}</button>`
   ).join('');
  }
  const catalog=$('#voice-catalog');
  const focus=document.activeElement;
  const rowFocus=catalog.contains(focus)?[focus.tagName,focus.value,focus.dataset.favorite,focus.dataset.preview]:null;
  catalog.innerHTML=Array.from(groups,([language,group],index)=>{
   return `<div role="tabpanel" id="voice-panel-${index}" aria-labelledby="voice-tab-${index}" hidden>${group.map(voice=>{
    const favorite=favorites.has(voice.id), key=attr(voice.id);
    return `<div class="voice-row${favorite?' voice-favorite':''}">
      <label><input type="radio" name="narration-voice" value="${key}" ${workflow.voice===voice.id?'checked':''}>
      <span><strong>${esc(voice.name)}</strong> <small>${esc(voice.engine)}</small></span></label>
      <button type="button" data-preview="${key}">Nghe thử</button>
      ${favoriteButton(voice,favorite)}
    </div>`;
   }).join('')}</div>`;
  }).join('');
  selectLanguage(activeIndex);
  if(rowFocus){
   const [tag,value,favorite,preview]=rowFocus;
   Array.from(catalog.querySelectorAll('input, button')).find(element=>
    element.tagName===tag&&element.value===value&&element.dataset.favorite===favorite&&element.dataset.preview===preview
   )?.focus();
  }
 }

 function jobVoicePicker(job,voiceId,disabled,groups,favorites){
  const voice=voices.find(row=>row.id===(voiceId||workflow.voice));
  const name=voice?`${voice.name} · ${voice.engine}`:(voiceId||workflow.voice);
  const current=voiceId?name:`Mặc định · ${name}`;
  if(disabled)return `<div class="voice-job-field">Giọng đọc<output class="voice-job-value">${esc(current)}</output></div>`;
  const languages=[...groups.keys()];
  const activeIndex=Math.max(0,languages.indexOf(voice?.language));
  const choice=(id,label)=>`<button type="button" class="voice-job-choice" data-job-voice="${attr(id)}" aria-pressed="${id===voiceId}">${esc(label)}</button>`;
  return `<div class="voice-job-field"><span>Giọng đọc</span>
    <details class="voice-job-picker" data-job-id="${attr(job.id)}">
     <summary aria-label="Giọng đọc · ${attr(current)}">${esc(current)}</summary>
     <div class="voice-job-options">
      ${choice('',`Mặc định · ${voices.find(row=>row.id===workflow.voice)?.name??workflow.voice}`)}
      <div class="voice-job-languages" role="group" aria-label="Ngôn ngữ giọng đọc">
       ${languages.map((language,index)=>`<button type="button" data-job-language="${index}" aria-pressed="${index===activeIndex}">${esc(language)}</button>`).join('')}
      </div>
      <div class="voice-job-language-list">
       ${Array.from(groups,([language,group],index)=>`<div class="voice-job-language" role="group" aria-label="${attr(language)}" ${index===activeIndex?'':'hidden'}>
        ${group.map(row=>`<div class="voice-job-option">
         ${choice(row.id,`${row.name} · ${row.engine}`)}${favoriteButton(row,favorites.has(row.id))}
        </div>`).join('')}
       </div>`).join('')}
      </div>
     </div>
    </details></div>`;
 }

 function selectJobLanguage(picker,index){
  picker.querySelectorAll('[data-job-language]').forEach((tab,position)=>tab.setAttribute('aria-pressed',position===index));
  picker.querySelectorAll('.voice-job-language').forEach((group,position)=>{group.hidden=position!==index});
  picker.querySelector('.voice-job-language-list').scrollTop=0;
 }

 function jobPickerView(picker){
  return {
   language:picker.querySelector('[data-job-language][aria-pressed="true"]')?.dataset.jobLanguage,
   scroll:picker.querySelector('.voice-job-language-list').scrollTop
  };
 }

 function restoreJobPickerView(picker,view){
  if(view.language!==undefined)selectJobLanguage(picker,Number(view.language));
  picker.querySelector('.voice-job-language-list').scrollTop=view.scroll;
 }

 function jobControls(job,styles,groups,favorites){
  const disabled=job.busy||job.stage!=='waiting'||Boolean(job.options);
  const voiceId=job.options?.voice??job.voice_id??'';
  const styleId=job.options?(job.options.style?.id??0):(job.style_id??'');
  const option=(value,label,selected)=>`<option value="${attr(String(value))}" ${String(value)===String(selected)?'selected':''}>${esc(label)}</option>`;
  const styleLabel=styles.find(style=>style.id===workflow.selected_style_id)?.name??'Không dùng style';
  const availableStyles=job.options?[job.options.style].filter(Boolean):styles;
  const styleOptions=availableStyles.map(style=>option(style.id,`${style.name}${style.local?' · AI local':''}`,styleId)).join('');
  const savedStyle=styleId&&!availableStyles.some(style=>style.id===styleId)
   ?option(styleId,'Style đã xóa · Hãy chọn lại',styleId):'';
  return `<div class="voice-job-settings">
    ${jobVoicePicker(job,voiceId,disabled,groups,favorites)}
    <label>Style hình ảnh<select data-job-field="style_id" data-id="${esc(job.id)}" ${disabled?'disabled':''}>
     ${option('',`Mặc định · ${styleLabel}`,styleId)}${option(0,'Không dùng style',styleId)}${savedStyle}${styleOptions}</select></label>
   </div>`;
 }

 function jobOutputControls(job){
  const output=job.project_root||job.options?.output||job.project_parent||'Downloads / TOOL V1 RING';
  const effects=job.video_effects??job.options?.video_effects??{};
  const enabled=effects.enabled!==false&&['zoom','entrance'].some(key=>effects[key]&&effects[key]!=='none');
  const editable=!job.busy&&job.stage!=='done';
  const canPick=editable&&!job.project_root;
  return `<div class="queue-output">
   <span class="queue-output-path" title="${attr(output)}">Xuất vào ${esc(output)}</span>
   <button type="button" data-job-effects="${attr(job.id)}" aria-haspopup="dialog" ${editable?'':'disabled'}>Hiệu ứng · ${enabled?'Bật':'Tắt'}</button>
   <button type="button" data-job-output="${attr(job.id)}" ${canPick?'':'disabled'}>Chọn thư mục xuất</button>
   ${canPick&&(job.project_parent||job.options?.output)?`<button type="button" data-job-output-clear="${attr(job.id)}">Dùng Downloads</button>`:''}
  </div>`;
 }

 function renderSegmentVoice(groups,favorites){
  if(!segmentEdit)return;
  const key=JSON.stringify([segmentEdit.id,segmentEdit.voice,workflow.voice,workflow.favorites,voices.length]);
  if(key===segmentVoiceKey)return;
  segmentVoiceKey=key;
  const field=$('#audio-segment-voice');
  const previous=field.querySelector('details');
  const open=Boolean(previous?.open);
  const view=open?jobPickerView(previous):null;
  const focus=document.activeElement;
  const hadFocus=field.contains(focus);
  field.innerHTML=jobVoicePicker(segmentEdit,segmentEdit.voice,false,groups,favorites);
  const picker=field.querySelector('details');
  picker.open=open;
  if(view)restoreJobPickerView(picker,view);
  if(hadFocus){
   const star=Array.from(picker.querySelectorAll('[data-favorite]')).find(button=>button.dataset.favorite===focus.dataset.favorite);
   (star&&open?star:picker.querySelector('summary')).focus();
  }
 }

 function segmentStatus(message,error=false){
  const status=$('#audio-segment-status');
  status.textContent=message;
  status.hidden=!message;
  status.classList.toggle('is-error',error);
 }

 function automaticStageProgress(job){
  if(job.stage==='waiting'||job.stage==='voice')return {percent:job.progress,detail:`${job.progress}%`};
  if(job.stage==='video')return {percent:job.export_progress,detail:`${job.export_progress??0}%`};
  const count={
   split:{done:audioState.progress,total:audioState.total,label:'đoạn audio'},
   prompt:{...job.prompt_progress,label:'prompt'},
   image:{...job.image_progress,label:'prompt có ảnh'}
  }[job.stage];
  if(!count?.total)return {percent:0,detail:''};
  return {percent:count.done/count.total*100,detail:`${count.done}/${count.total} ${count.label}`};
 }

 function render(){
  const manual=workflow.jobs.filter(job=>!job.automatic);
  const queued=workflow.jobs.filter(job=>job.automatic);
  const nextAutomatic=queued.find(job=>job.stage!=='done');
  const automatic=nextAutomatic&&(workflow.automatic_running||nextAutomatic.options||nextAutomatic.error)?nextAutomatic:null;
  const locked=workflow.automatic_running||queued.some(job=>job.busy);
  const activeAutomatic=locked?automatic:null;
  const current=activeAutomatic?null:manual.find(job=>job.id===selectedManual)??manual.at(-1);
  showAutomaticAudioInputs(activeAutomatic);
  const stageProgress=automatic?automaticStageProgress(automatic):null;
  const automaticVoice=voices.find(voice=>voice.id===automatic?.options?.voice);
  const voiceInput=$('#voice-txt');
  if(activeAutomatic){
   manualVoiceInput??=voiceInput.value;
   voiceInput.value=automatic.txt_path??'';
  }else if(manualVoiceInput!==null){
   voiceInput.value=manualVoiceInput;
   manualVoiceInput=null;
  }
  $('#voice-pick').disabled=Boolean(activeAutomatic);
  $('#voice-manual-jobs').hidden=Boolean(activeAutomatic);
  transfer=current?.transfer_ready?current:null;
  const restored=queued.some(job=>job.stage!=='done'&&(job.options||job.error));
  const waiting=queued.some(job=>job.stage!=='done');
  const activeVoice=voices.find(voice=>voice.id===workflow.voice);
  $('#voice-selected').textContent=activeVoice?`${activeVoice.name} · ${activeVoice.engine}`:'Chưa chọn giọng';
  const deferred=manual.some(job=>job.stage!=='done'&&!job.busy&&(job.error||!workflow.manual_running));
  $('#voice-quick').disabled=automaticStarting||locked||!waiting||restored||queueSaves>0;
  $('#voice-continue').disabled=automaticStarting||locked||!restored||queueSaves>0;
  const stopping=automaticStopPending||workflow.automatic_stopping;
  $('#voice-stop').disabled=stopping||!workflow.automatic_running;
  $('#voice-stop').textContent=stopping?'Đang dừng…':'Dừng';
  $('#voice-manual-continue').disabled=Boolean(activeAutomatic)||!deferred;
  $('#voice-create').disabled=Boolean(activeAutomatic)||!voiceInput.value||!activeVoice;
  $('#voice-transfer').disabled=!transfer||Boolean(activeAutomatic);
  const voiceJob=activeAutomatic??current??automatic??queued.findLast(job=>job.stage==='done');
  const voiceFinished=voiceJob?.progress===100;
  const voiceStage=voiceFinished?'Đã tạo giọng':voiceJob?.error||stageLabels[voiceJob?.stage];
  const voiceStopping=automatic&&stopping&&!voiceFinished?'Đang dừng · ':'';
  showPercent('voice-progress',voiceJob?.progress);
  $('#voice-status').textContent=voiceJob
   ?`${voiceJob.name} · ${voiceStopping}${voiceStage} · ${voiceJob.progress}%`
   :'Chưa tạo giọng';
  const showAutomaticStage=automatic&&automatic.stage!=='waiting'&&automatic.stage!=='voice';
  $('#voice-automatic').hidden=!showAutomaticStage;
  if(showAutomaticStage){
   const progress=$('#voice-automatic-progress');
   showPercent('voice-automatic-progress',stageProgress.percent);
   progress.setAttribute('aria-label',`Tiến độ ${stageLabels[automatic.stage]}`);
   const stage=automatic.error||stageLabels[automatic.stage];
   const detail=stopping?`Đang dừng · ${stage}`:automatic.error?stage:locked?`Đang chạy · ${stage}`:`Tạm dừng · ${stage}`;
   const message=['Tạo nhanh',automatic.name,automaticVoice?.name,automaticVoice?.engine,detail,stageProgress.detail]
    .filter(Boolean).join(' · ');
   const status=$('#voice-automatic-status');
   if(status.textContent!==message)status.textContent=message;
  }
  $('#voice-queue-settings').textContent=activeVoice
   ?`Giọng đang chọn: ${activeVoice.name} · ${activeVoice.engine} · ${workflow.threads} luồng`:'';
  $('#voice-output').value=workflow.audio_output??'';
  $('#voice-output-clear').disabled=!$('#voice-output').value;
  if(!voiceThreadsSave&&document.activeElement!==$('#voice-threads'))$('#voice-threads').value=workflow.threads;
  const styles=workflow.styles??[];
  const favorites=new Set(workflow.favorites);
  const groups=groupVoices(favorites);
  const key=JSON.stringify([workflow.jobs,locked,current?.id,stageProgress?.detail,workflow.voice,workflow.selected_style_id,styles,voices.length,workflow.favorites]);
  if(!queueSaves&&key!==queueKey){
   queueKey=key;
   const queue=$('#voice-queue');
   const openPickers=new Map(Array.from(queue.querySelectorAll('.voice-job-picker[open]'),picker=>[
    picker.dataset.jobId,jobPickerView(picker)
   ]));
   const focused=document.activeElement.closest('.voice-job-picker');
   const focusedId=focused?.dataset.jobId;
   const focusedFavorite=document.activeElement.dataset.favorite;
   queue.innerHTML=queued.map(job=>{
    const paused=!locked&&job.options&&job.stage!=='done';
    const statusClass=job.error?'is-error':job.stage==='done'?'is-done':job.busy?'is-running':paused?'is-paused':'is-waiting';
    return `<li class="voice-queue-card ${statusClass}">
    <header class="voice-queue-head">
     <div class="voice-queue-file">
      <span class="voice-queue-file-icon" aria-hidden="true"></span>
      <strong title="${attr(job.txt_path)}">${esc(job.name)}</strong>
     </div>
     <div class="voice-queue-actions">
      ${!locked&&job.stage==='waiting'&&!job.options?`
       <button type="button" data-move="-1" data-id="${job.id}" aria-label="Đưa lên" title="Đưa lên">↑</button>
       <button type="button" data-move="1" data-id="${job.id}" aria-label="Đưa xuống" title="Đưa xuống">↓</button>`:''}
      ${!locked?`<button type="button" class="voice-queue-remove" data-remove="${job.id}">Bỏ khỏi hàng chờ</button>`:''}
     </div>
    </header>
    <div class="voice-queue-status">
     ${esc(job.error||(paused?`Tạm dừng · ${stageLabels[job.stage]} · Bấm Tiếp tục`:job.busy?`Đang chạy · ${stageLabels[job.stage]}`:stageLabels[job.stage]))}${job===automatic&&!job.error&&stageProgress.detail?` · ${esc(stageProgress.detail)}`:''}
    </div>
    ${job.video?`<small class="voice-queue-video">${esc(job.video)}</small>`:''}
    ${jobControls(job,styles,groups,favorites)}
    ${jobOutputControls(job)}
   </li>`;
   }).join('');
   for(const picker of queue.querySelectorAll('.voice-job-picker')){
    const id=picker.dataset.jobId;
    if(openPickers.has(id)){
     picker.open=true;
     restoreJobPickerView(picker,openPickers.get(id));
    }
    if(id===focusedId){
     const star=Array.from(picker.querySelectorAll('[data-favorite]')).find(button=>button.dataset.favorite===focusedFavorite);
     if(star&&picker.open)star.focus();
     else picker.querySelector('summary').focus();
    }
   }
   $('#voice-manual-jobs').innerHTML=manual.slice().reverse().map(job=>`<li><div><strong>${esc(job.name)}</strong>
    <span>${esc(job.error||stageLabels[job.stage])} · ${job.progress}%</span>
    ${job.transfer_ready&&current?.id===job.id?`<small>${esc(job.media_path)}</small><small>${esc(job.srt_path)}</small>`:''}</div>
    <button type="button" data-manual="${job.id}" aria-pressed="${current?.id===job.id}">Xem</button></li>`).join('');
  }
  renderSegmentVoice(groups,favorites);
  if(!favoritesSaving)renderCatalog(groups,favorites);
 }

 async function refreshVoice(){
  const version=++refreshVersion;
  const threadsVersion=voiceThreadsVersion;
  const result=await api('/api/voice/state');
  if(version<appliedRefreshVersion)return;
  appliedRefreshVersion=version;
  if(workflow&&threadsVersion!==voiceThreadsVersion)result.threads=workflow.threads;
  workflow=result;
  render();
 }

 async function choose(kind){
  return await api(`/api/voice/pick/${kind}`);
 }

 async function action(button, work){
  button.disabled=true;
  try{await work();await refreshVoice()}catch(error){toast(error.message)}
  finally{button.disabled=false;if(workflow)render()}
 }

 async function start(automatic, paths){
  if(automatic)await persistSchedulerSettings();
  if(voiceThreadsSave)await voiceThreadsSave;
  await post('/api/voice/start',{
   automatic,paths,project_parent:automatic?undefined:$('#project-parent').value,
   max_words:Number($('#max-words').value),limit_enabled:$('#limit-enabled').checked
  });
 }

 async function startAutomatic(button){
  if(automaticStarting)return;
  automaticStarting=true;
  render();
  try{await action(button,()=>start(true))}
  finally{automaticStarting=false;render()}
 }

 $('#voice-pick').onclick=event=>action(event.currentTarget,async()=>{
  const {path}=await choose('txt');
  if(path)$('#voice-txt').value=path;
 });
 $('#voice-output-pick').onclick=event=>action(event.currentTarget,async()=>{
  const {path}=await choose('folder');
  if(path)await settings({audio_output:path});
 });
 $('#voice-output-clear').onclick=event=>action(event.currentTarget,()=>settings({audio_output:''}));
 $('#voice-threads').onchange=async()=>{
  const field=$('#voice-threads');
  if(!field.value||!field.checkValidity()){
   field.value=workflow.threads;
   return;
  }
  const threads=field.valueAsNumber;
  const save=settings({threads});
  voiceThreadsSave=save;
  try{
   await save;
   if(save===voiceThreadsSave)workflow.threads=threads;
  }
  catch(error){if(save===voiceThreadsSave)toast(error.message)}
  finally{
   if(save===voiceThreadsSave){
    voiceThreadsSave=null;
    voiceThreadsVersion++;
    await refreshVoice().catch(error=>toast(error.message));
   }
  }
 };
 $('#voice-queue-add').onclick=event=>action(event.currentTarget,async()=>{
  const {paths}=await choose('txt-list');
  if(paths.length)await post('/api/voice/queue',{automatic:true,paths});
 });
 $('#voice-quick').onclick=event=>startAutomatic(event.currentTarget);
 $('#voice-continue').onclick=event=>startAutomatic(event.currentTarget);
 $('#voice-stop').onclick=async event=>{
  automaticStopPending=true;
  const button=event.currentTarget;
  render();
  try{await action(button,()=>post('/api/voice/stop',{}))}
  finally{automaticStopPending=false;render()}
 };
 $('#voice-manual-continue').onclick=event=>action(event.currentTarget,()=>start(false));
 $('#voice-create').onclick=event=>action(event.currentTarget,async()=>{
  await start(false,[$('#voice-txt').value]);
  selectedManual=null;
 });
 $('#voice-queue').onclick=event=>{
  const button=event.target.closest('button');
  if(!button)return;
  if(button.dataset.jobEffects){
   const job=workflow.jobs.find(item=>item.id===button.dataset.jobEffects);
   if(job)openVideoEffects(job.video_effects??job.options?.video_effects??{},
    effects=>saveJobSetting(button,job.id,'video_effects',effects));
   return;
  }
  if(button.dataset.jobOutput)return pickJobOutput(button);
  if(button.dataset.jobOutputClear)return saveJobSetting(button,button.dataset.jobOutputClear,'project_parent',null);
  if(button.hasAttribute('data-job-language'))return selectJobLanguage(button.closest('.voice-job-picker'),Number(button.dataset.jobLanguage));
  if(button.dataset.favorite)return toggleFavorite(button.dataset.favorite);
  if(button.hasAttribute('data-job-voice')){
   const picker=button.closest('.voice-job-picker');
   if(picker.getAttribute('aria-busy')==='true')return;
   picker.setAttribute('aria-busy','true');
   picker.open=false;
   picker.querySelector('summary').focus();
   return saveJobSetting(button,picker.dataset.jobId,'voice_id',button.dataset.jobVoice||null)
    .finally(()=>picker.removeAttribute('aria-busy'));
  }
  if(button?.dataset.remove)action(button,()=>api(`/api/voice/queue/${button.dataset.remove}`,{method:'DELETE'}));
  if(button?.dataset.move)action(button,()=>post(`/api/voice/queue/${button.dataset.id}/move`,{direction:Number(button.dataset.move)}));
 };
 async function pickJobOutput(button){
  queueSaves++;
  button.disabled=true;
  render();
  try{
   const {path}=await api('/api/picker/folder');
   if(path)await saveJobSetting(button,button.dataset.jobOutput,'project_parent',path);
  }catch(error){toast(error.message)}
  finally{
   queueSaves--;
   button.disabled=false;
   render();
  }
 }
 async function saveJobSetting(control,id,field,value){
  queueSaves++;
  control.disabled=true;
  render();
  try{
   await api(`/api/voice/queue/${id}`,{method:'PATCH',body:JSON.stringify({[field]:value})});
   await refreshVoice();
   return true;
  }catch(error){toast(error.message);return false}
  finally{
   queueSaves--;
   control.disabled=false;
   queueKey='';
   render();
  }
 }
 $('#voice-queue').onchange=event=>{
  const select=event.target.closest('select[data-job-field="style_id"]');
  if(select)saveJobSetting(select,select.dataset.id,'style_id',select.value===''?null:Number(select.value));
 };
 const segmentDialog=$('#audio-segment-editor');
 $('#audio-results').onclick=event=>{
  const button=event.target.closest('[data-audio-segment]');
  const row=button&&audioState.results.find(item=>Number(item.id)===Number(button.dataset.audioSegment));
  if(!row||!audioState.editable||!workflow)return;
  segmentEdit={id:Number(row.id),root:audioState.project_root,voice:row.voice_id??''};
  segmentVoiceKey='';
  $('#audio-segment-title').textContent=`Sửa đoạn ${row.id}`;
  $('#audio-segment-time').textContent=row.time||'';
  $('#audio-segment-text').value=row.content;
  segmentStatus('');
  const favorites=new Set(workflow.favorites);
  renderSegmentVoice(groupVoices(favorites),favorites);
  segmentDialog.showModal();
  $('#audio-segment-text').focus();
 };
 $('#audio-segment-voice').onclick=event=>{
  const button=event.target.closest('button');
  if(button?.hasAttribute('data-job-language'))return selectJobLanguage(button.closest('.voice-job-picker'),Number(button.dataset.jobLanguage));
  if(!button||segmentSaving)return;
  if(button.dataset.favorite)return toggleFavorite(button.dataset.favorite);
  if(button.hasAttribute('data-job-voice')){
   segmentEdit.voice=button.dataset.jobVoice;
   button.closest('details').open=false;
   const favorites=new Set(workflow.favorites);
   renderSegmentVoice(groupVoices(favorites),favorites);
   $('#audio-segment-voice summary').focus();
  }
 };
 segmentDialog.oncancel=event=>{if(segmentSaving)event.preventDefault()};
 segmentDialog.onclose=()=>{
  segmentEdit=null;
  segmentVoiceKey='';
  $('#audio-segment-voice').replaceChildren();
 };
 $('#audio-segment-close').onclick=$('#audio-segment-cancel').onclick=()=>segmentDialog.close();
 $('#audio-segment-form').onsubmit=async event=>{
  event.preventDefault();
  if(segmentSaving||!segmentEdit)return;
  const text=$('#audio-segment-text');
  const content=text.value.trim();
  if(!content){segmentStatus('Nhập lời đọc cho đoạn này.',true);text.focus();return}
  const {id,root,voice}=segmentEdit;
  const controls=['#audio-segment-save','#audio-segment-cancel','#audio-segment-close'].map($);
  segmentSaving=true;
  controls.forEach(button=>button.disabled=true);
  text.readOnly=true;
  $('#audio-segment-voice').inert=true;
  segmentStatus('Đang tạo lại audio…');
  try{
   const result=await post(`/api/audio/segments/${id}/regenerate`,{project_root:root,content,voice_id:voice});
   if(state.project?.root===root)$('#prompts').value=result.contents.join('\n');
   segmentDialog.close();
   toast(`Đã tạo lại audio đoạn ${id}`);
   await refresh();
  }catch(error){segmentStatus(error.message,true)}
  finally{
   segmentSaving=false;
   controls.forEach(button=>button.disabled=false);
   text.readOnly=false;
   $('#audio-segment-voice').inert=false;
  }
 };
 $('#voice-manual-jobs').onclick=event=>{
  const button=event.target.closest('[data-manual]');
  if(button){selectedManual=button.dataset.manual;render()}
 };
 $('#voice-transfer').onclick=()=>{
  if(!transfer||automaticAudioJob)return;
  fillAudioInputs(transfer,transfer.id);
  saveAudioOptions();
  $('#start-audio').scrollIntoView({block:'nearest'});
 };
 $('#voice-languages').onclick=event=>{
  const tab=event.target.closest('[role="tab"]');
  if(tab)selectLanguage(Number(tab.dataset.languageIndex));
 };
 $('#voice-languages').onkeydown=event=>{
  const tab=event.target.closest('[role="tab"]');
  if(!tab)return;
  const index=Number(tab.dataset.languageIndex), count=event.currentTarget.childElementCount;
  const target={ArrowLeft:(index+count-1)%count,ArrowRight:(index+1)%count,Home:0,End:count-1}[event.key];
  if(!Number.isInteger(target))return;
  event.preventDefault();
  selectLanguage(target,true);
 };
 $('#voice-catalog').onchange=event=>{
  if(event.target.name!=='narration-voice')return;
  settings({voice:event.target.value}).then(refreshVoice).catch(error=>toast(error.message));
 };
 $('#voice-catalog').onclick=async event=>{
  const button=event.target.closest('button');
  if(!button)return;
  const {favorite,preview}=button.dataset;
  if(favorite)return toggleFavorite(favorite);
  if(preview){
   button.disabled=true;
   button.textContent='Đang tải…';
   try{
    const response=await fetch('/api/voice/preview',{
     method:'POST',headers:{'Content-Type':'application/json'},
     body:JSON.stringify({voice:preview,text:$('#voice-preview-text').value})
    });
    if(!response.ok)throw new Error((await response.json()).error);
    if(previewUrl)URL.revokeObjectURL(previewUrl);
    previewUrl=URL.createObjectURL(await response.blob());
    const player=$('#voice-preview-player');
    player.src=previewUrl;
    player.hidden=false;
    await player.play().catch(()=>{});
   }catch(error){toast(error.message)}
   finally{button.disabled=false;button.textContent='Nghe thử'}
  }
 };

 api('/api/voice/catalog').then(result=>{
  voices=result.voices;
  return refreshVoice();
 }).catch(error=>toast(error.message));
 async function pollVoice(){
  try{await refreshVoice()}catch{}
  setTimeout(pollVoice,1500);
 }
 setTimeout(pollVoice,1500);
})();
