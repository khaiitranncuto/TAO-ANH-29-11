{
 const samples={
  '16:9':{file:'flow-16x9.png',width:1376,height:768},
  '9:16':{file:'flow-9x16.png',width:768,height:1376}
 };
 const dialog=$('#logo-dialog');
 const stage=$('#logo-stage');
 const image=$('#logo-sample');
 const box=$('#logo-region-box');
 const upload=$('#logo-upload');
 const save=$('#save-logo-region');
 const status=$('#logo-dialog-status');
 const ratioSelect=$('#logo-region-ratio');
 let ratio, region, dragStart, uploadUrl, uploadVersion=0, dialogVersion=0;

 function drawRegion(){
  box.hidden=!region;
  save.disabled=!region||region[2]-region[0]<0.002||region[3]-region[1]<0.002;
  if(!region)return;
  const [left,top,right,bottom]=region;
  Object.assign(box.style,{left:`${left*100}%`,top:`${top*100}%`,width:`${(right-left)*100}%`,height:`${(bottom-top)*100}%`});
 }

 function point(event){
  const {left,top,width,height}=image.getBoundingClientRect();
  const clamp=value=>Math.min(1,Math.max(0,value));
  return [clamp((event.clientX-left)/width),clamp((event.clientY-top)/height)];
 }

 function loadSample(){
  uploadVersion++;
  if(uploadUrl)URL.revokeObjectURL(uploadUrl);
  uploadUrl=null;
  dragStart=null;
  ratio=ratioSelect.value;
  region=state.scheduler.logo_regions?.[ratio]||null;
  image.src=`/static/logo-samples/${samples[ratio].file}`;
  status.textContent=`Ảnh mẫu Flow ${ratio}`;
  drawRegion();
 }
 ratioSelect.onchange=()=>{
  dialogVersion++;
  loadSample();
 };
 $('#open-logo-region').onclick=()=>{
  loadSample();
  dialog.showModal();
 };

 dialog.addEventListener('close',()=>{
  dialogVersion++;
  uploadVersion++;
  if(uploadUrl)URL.revokeObjectURL(uploadUrl);
  uploadUrl=null;
  upload.value='';
  dragStart=null;
 });

 upload.onchange=async()=>{
  const [file]=upload.files;
  upload.value='';
  if(!file)return;
  const version=++uploadVersion;
  const candidate=URL.createObjectURL(file);
  const preview=new Image();
  preview.src=candidate;
  try{
   await preview.decode();
   if(version!==uploadVersion)return;
   const [w,h]=ratio.split(':').map(Number);
   const native=samples[ratio];
   const matchesFlowSample=preview.naturalWidth===native.width&&preview.naturalHeight===native.height;
   if(!matchesFlowSample&&preview.naturalWidth*h!==preview.naturalHeight*w){
    status.textContent=`Ảnh ${preview.naturalWidth} × ${preview.naturalHeight} không đúng tỷ lệ ${ratio}.`;
    return;
   }
   if(uploadUrl)URL.revokeObjectURL(uploadUrl);
   uploadUrl=candidate;
   image.src=uploadUrl;
   status.textContent=`Đã nạp ảnh ${ratio}. Bạn có thể khoanh lại vùng xóa.`;
  }catch{
   if(version===uploadVersion)status.textContent='Không đọc được ảnh đã chọn.';
  }finally{
   if(candidate!==uploadUrl)URL.revokeObjectURL(candidate);
  }
 };

 stage.onpointerdown=event=>{
  if(event.button!==0||dragStart||!image.complete||!image.naturalWidth)return;
  stage.setPointerCapture(event.pointerId);
  dragStart={id:event.pointerId,point:point(event),previous:region};
 };
 stage.onpointermove=event=>{
  if(dragStart?.id!==event.pointerId)return;
  const [x,y]=point(event);
  const [startX,startY]=dragStart.point;
  region=[Math.min(startX,x),Math.min(startY,y),Math.max(startX,x),Math.max(startY,y)];
  drawRegion();
 };
 stage.onpointerup=event=>{
  if(dragStart?.id!==event.pointerId)return;
  stage.onpointermove(event);
  if(save.disabled)region=dragStart.previous;
  dragStart=null;
  drawRegion();
 };
 stage.onpointercancel=()=>{
  if(dragStart)region=dragStart.previous;
  dragStart=null;
  drawRegion();
 };

 save.onclick=async()=>{
  const version=dialogVersion;
  const savedRatio=ratio;
  save.disabled=true;
  try{
   const result=await api('/api/logo-region',{method:'POST',body:JSON.stringify({ratio:savedRatio,region})});
   (state.scheduler.logo_regions??={})[savedRatio]=result.region;
   if(version===dialogVersion)dialog.close();
   toast(`Đã lưu vùng xóa logo ${savedRatio}`);
  }catch(error){if(version===dialogVersion){status.textContent=error.message;drawRegion()}}
 };
}
