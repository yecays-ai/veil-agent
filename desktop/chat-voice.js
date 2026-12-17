function syncVoiceClock(clock, audio, seconds) {
  if (Number.isFinite(seconds) && seconds > 0) clock.dataset.duration = seconds;
  const duration = Number.isFinite(audio?.duration) && audio.duration > 0
    ? audio.duration : Number(clock.dataset.duration);
  const started = audio && !audio.ended && (!audio.paused || audio.currentTime > 0);
  if (!started || !Number.isFinite(duration)) {
    clock.textContent = formatVoiceTime(duration);
    return;
  }
  const remaining = Math.min(Math.max(1, Math.floor(duration)), Math.round(duration - audio.currentTime));
  clock.textContent = remaining > 0 ? formatVoiceTime(remaining) : '0:00';
}

function bindVoiceClock(clock, audio, duration) {
  const update = () => syncVoiceClock(clock, audio);
  syncVoiceClock(clock, audio, duration);
  for (const event of ['loadedmetadata', 'durationchange', 'timeupdate', 'play', 'pause', 'ended'])
    audio.addEventListener(event, update);
}

function formatVoiceTime(seconds){if(!Number.isFinite(seconds)||seconds<=0)return'--:--';const n=Math.max(1,Math.floor(seconds));return Math.floor(n/60)+':'+String(n%60).padStart(2,'0')}
function updateVoiceMessage(node,media){
  const wrap=node.querySelector('.msg-voice');if(!wrap)return;
  const clock=wrap.querySelector('.voice-clock');
  if(clock) syncVoiceClock(clock,wrap.querySelector('audio'),media.duration);
  const transcript=(media.transcript||'').trim();
  let textBox=wrap.querySelector('.voice-transcript');
  if(!textBox){textBox=document.createElement('div');textBox.className='voice-transcript';textBox.hidden=true;wrap.appendChild(textBox)}
  textBox.textContent=transcript;
  let status=wrap.querySelector('.voice-status');
  if(!status){status=document.createElement('span');status.className='voice-status';wrap.appendChild(status)}
  const error=media.recording_missing?'录音已不存在，请重新录制':media.delivery_error||media.transcription_error;
  status.textContent=error||((media.transcription_pending||!transcript)?'正在转写…':'');
  status.classList.toggle('voice-error',!!error);
  let retry=wrap.querySelector('.voice-retry');
  if(error&&!media.recording_missing){
    if(!retry){retry=document.createElement('button');retry.type='button';retry.className='voice-retry';wrap.appendChild(retry)}
    retry.disabled=false;retry.textContent=media.delivery_error?'重试发送':'重试识别';
    retry.onclick=()=>retryVoice(media,retry,wrap);
  }else if(retry)retry.remove();
}
function createVoiceBubble(kind,text,media){
  const wrap=document.createElement('div');wrap.className='msg-voice';
  const row=document.createElement('div');row.className='voice-player';
  const play=document.createElement('button');play.type='button';play.className='voice-play';play.innerHTML=window.veilIcon('play',16);play.setAttribute('aria-label','播放语音');
  const wave=document.createElement('span');wave.className='voice-wave';wave.setAttribute('aria-hidden','true');
  for(let i=0;i<9;i++){const bar=document.createElement('i');wave.appendChild(bar)}
  const clock=document.createElement('span');clock.className='voice-clock';
  const status=document.createElement('span');status.className='voice-status';
  const audio=document.createElement('audio');audio.preload='metadata';audio.hidden=true;
  audio.setAttribute('aria-label',kind==='assistant'?(characterName()+' 的语音消息'):'语音消息');
  if(media.localUrl)audio.src=media.localUrl;else if(canLoadChatMedia)window.veilDesktop.mediaUrl(media.filename).then(url=>{audio.src=url}).catch(()=>{});
  bindVoiceClock(clock,audio,media.duration);
  audio.onended=()=>{play.innerHTML=window.veilIcon('play',16);play.setAttribute('aria-label','播放语音');wrap.classList.remove('playing');if(kind==='assistant'){const mid=wrap.closest('.msg')?.dataset?.messageId;if(mid)window.veilInteractions?.reportVoiceState(mid,'played_complete')}};
  play.onclick=async()=>{if(audio.paused){try{await audio.play();play.innerHTML=window.veilIcon('pause',16);play.setAttribute('aria-label','暂停语音');wrap.classList.add('playing');if(kind==='assistant'){const mid=wrap.closest('.msg')?.dataset?.messageId;if(mid)window.veilInteractions?.reportVoiceState(mid,'played_partial')}}catch{status.textContent='这段语音播不了'}}else{audio.pause();play.innerHTML=window.veilIcon('play',16);play.setAttribute('aria-label','播放语音');wrap.classList.remove('playing')}};
  row.append(play,wave,clock);wrap.append(row,audio,status);
  if(kind==='assistant'){
    const line=document.createElement('div');line.className='voice-transcript';line.hidden=true;line.textContent=(text||'').trim();wrap.append(line);
  }else updateVoiceMessage({querySelector:()=>wrap},media);
  return wrap;
}

async function sendVoice(media){
  const text='[voice message]',requestId='voice-send-'+media.id;
  try{
    const response=await api('/api/send',{text,request_id:requestId,media:{id:media.id}});
    if(!response.ok){
      const result=await response.json();
      if(result.error==='invalid media'&&!findMessageBubble(requestId))
        Object.assign(media,{recording_missing:true,delivery_error:'录音已不存在，请重新录制',transcription_pending:false});
      throw Object.assign(new Error(result.error||'send'),{media:result.media||{}});
    }
  }catch(error){
    if(!findMessageBubble(requestId)){
      Object.assign(media,error.media);
      throw error;
    }
  }
  media.delivery_error='';
}

function voiceMime(){
  for(const mime of ['audio/webm;codecs=opus','audio/webm','audio/ogg;codecs=opus','audio/mp4'])if(MediaRecorder.isTypeSupported?.(mime))return mime;
  return '';
}
function stopVoiceTracks(){if(voiceStream){voiceStream.getTracks().forEach(track=>track.stop());voiceStream=null}}
function resetVoiceButton(){
  clearInterval(voiceTimer);
  voiceTimer=null;
  voiceHold.dataset.recording='false';
  voiceHold.setAttribute('aria-pressed','false');
  voiceHold.setAttribute('aria-label','录制语音消息');
  voiceHold.title='录制语音消息';
  voiceHold.innerHTML=window.veilIcon('mic',18);
  $('voice-record-status').hidden=true;
  $('voice-record-cancel').hidden=true
}
async function startVoice(){
  if(voiceRecorder||voicePermissionPending||voiceSending||sending||stopping||stopped)return;
  if(!navigator.mediaDevices?.getUserMedia||typeof MediaRecorder==='undefined'){add('error','这个环境不能录音');return}
  voiceCancelled=false;voicePermissionPending=true;voiceChunks=[];syncComposing();setBusy(busy);
  try{
    const stream=await navigator.mediaDevices.getUserMedia({audio:true});voicePermissionPending=false;
    if(voiceCancelled){stream.getTracks().forEach(track=>track.stop());voiceCancelled=false;resetVoiceButton();syncComposing();setBusy(busy);return}
    voiceStream=stream;
    const mime=voiceMime();voiceRecorder=new MediaRecorder(voiceStream,mime?{mimeType:mime}:undefined);voiceStarted=Date.now();
    voiceRecorder.ondataavailable=e=>{if(e.data?.size)voiceChunks.push(e.data)};
    voiceRecorder.onstop=finishVoice;
    voiceRecorder.start(500);
    syncComposing();
    voiceHold.dataset.recording='true';
    voiceHold.setAttribute('aria-pressed','true');
    voiceHold.setAttribute('aria-label','点一下结束并发送');
    voiceHold.title='点一下结束并发送';
    $('voice-record-status').hidden=false;
    $('voice-record-cancel').hidden=false;
    $('voice-record-label').textContent='录音中 0:00 · 再点一次发送';
    setBusy(busy);
    voiceTimer=setInterval(()=>{
      const seconds=Math.floor((Date.now()-voiceStarted)/1000);
      $('voice-record-label').textContent='录音中 '+Math.floor(seconds/60)+':'+String(seconds%60).padStart(2,'0')+' · 再点一次发送';
      if(seconds>=120)stopVoice(false)
    },250);
  }catch(e){voicePermissionPending=false;stopVoiceTracks();voiceRecorder=null;syncComposing();resetVoiceButton();setBusy(busy);if(!voiceCancelled)add('error','无法使用麦克风，请在设置里允许');voiceCancelled=false}
}
function stopVoice(cancel){
  if(!voiceRecorder){if(voicePermissionPending)voiceCancelled=true;return}voiceCancelled=voiceCancelled||cancel;resetVoiceButton();
  if(voiceRecorder.state!=='inactive')voiceRecorder.stop();
}
async function uploadVoice(blob,mime,duration){
  const dataUrl=await fileAsDataUrl(blob),comma=dataUrl.indexOf(',');
  const payload={mime,name:'voice-'+Date.now(),data:dataUrl.slice(comma+1),send_first:true};
  if(Number.isFinite(duration)&&duration>0)payload.duration=duration;
  const r=await api('/api/voice',payload,15000);
  let result={};try{result=await r.json()}catch(e){}
  if(!r.ok||!result.media)throw new Error(result.error||'录音保存失败');
  return result.media;
}
async function finishVoice(){
  const duration=voiceStarted?Math.max(1,Math.round((Date.now()-voiceStarted)/1000)):0;
  const recorder=voiceRecorder;voiceRecorder=null;stopVoiceTracks();resetVoiceButton();
  if(voiceCancelled){voiceCancelled=false;syncComposing();setBusy(busy);add('notice','录音已取消');return}
  const mime=(recorder.mimeType||voiceChunks[0]?.type||'audio/webm').split(';')[0];
  const blob=new Blob(voiceChunks,{type:mime});voiceChunks=[];
  if(!blob.size){syncComposing();setBusy(busy);add('error','没录到声音，重试');return}
  if(blob.size>10*1024*1024){syncComposing();setBusy(busy);add('error','录音超过 10 MB，未保存');return}
  voiceSending=true;syncComposing();setBusy(busy);voiceHold.title='正在发送…';
  let savedMedia=null;
  try{
    savedMedia=await uploadVoice(blob,mime,duration);
    savedMedia.transcription_pending=true;
    flushRevealQueue();
    add('user','[voice message]',undefined,new Date().toISOString(),savedMedia);
    try{
      await sendVoice(savedMedia)
    }catch(error){
      if(error.media)Object.assign(savedMedia,error.media);
      if(!savedMedia.delivery_error)savedMedia.delivery_error='语音已存，未发送；刷新会丢失，请点重试';
      updateVoiceMessage([...col.querySelectorAll('.msg')].find(node=>node.dataset.mediaId===savedMedia.id),savedMedia)
    }
  }catch(e){
    const id='local-'+newMessageId(),localUrl=URL.createObjectURL(blob);
    savedMedia={id,filename:'voice.webm',mime,kind:'voice',localUrl,transcription_pending:false,delivery_error:'语音没存上，刷新/关窗会丢失，请点重试'};
    unsentVoiceBlobs.set(id,{blob,mime,duration});add('user','[voice message]',undefined,new Date().toISOString(),savedMedia);
  }
  finally{voiceSending=false;resetVoiceButton();syncComposing();setBusy(busy)}
}
async function retryVoice(media,button,wrap){
  button.disabled=true;button.textContent=media.delivery_error?'正在发送…':'正在识别…';
  try{
    const local=unsentVoiceBlobs.get(media.id);
    if(local){
      const localId=media.id,uploaded=await uploadVoice(local.blob,local.mime,local.duration);Object.assign(media,uploaded);delete media.localUrl;media.transcription_pending=true;unsentVoiceBlobs.delete(localId);
      const message=wrap.closest('.msg');if(message)message.dataset.mediaId=media.id;
      await sendVoice(media);updateVoiceMessage(message,media);return;
    }
    if(media.delivery_error&&media.transcript){await sendVoice(media);updateVoiceMessage(wrap.closest('.msg'),media);return}
    const r=await api('/api/voice/retry',{media_id:media.id},60000),result=await r.json(),missing=r.status===404;
    if(!r.ok&&!missing)throw new Error('retry');
    Object.assign(media,result.media||{},{transcription_pending:false,recording_missing:missing});
    if(result.transcript){media.transcript=result.transcript;await sendVoice(media)}
    else media.transcription_error=result.transcription_error||'没识别出文字，可重试';
    updateVoiceMessage(wrap.closest('.msg'),media);
  }catch(e){if(e.media)Object.assign(media,e.media);else{media.transcription_error=media.transcript?'结果未确认，录音还在':'重试失败，录音还在';media.transcription_pending=false}updateVoiceMessage(wrap.closest('.msg'),media);button.disabled=false}
}
