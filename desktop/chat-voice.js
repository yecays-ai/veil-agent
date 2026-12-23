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
function findVoiceBubble(id){
  return [...col.querySelectorAll('.msg[data-media-id]')].find(node=>node.dataset.mediaId===id);
}
function discardVoiceDraft(node){
  node.releaseVoicePreview?.();
  scrollIfFollowing(()=>{node.remove();syncMessageReceipt()});
}
function updateVoiceMessage(wrap,media){
  if(!wrap)return;
  media=media.id?{character_listen_count:wrap.voiceMedia?.character_listen_count,character_transcript_read_count:wrap.voiceMedia?.character_transcript_read_count,...media}:{...wrap.voiceMedia,...media};
  wrap.voiceMedia=media;
  syncVoiceClock(wrap.querySelector('.voice-clock'),wrap.querySelector('audio'),media.duration);
  const text=wrap.querySelector('.voice-transcript'),status=wrap.querySelector('.voice-status'),actions=wrap.querySelector('.voice-actions');
  text.textContent=(media.transcript||'').trim();
  const error=media.recording_missing?'录音已不存在':media.delivery_error||media.transcription_error;
  const count=Number(media.character_listen_count||0),reads=Number(media.character_transcript_read_count||0);
  const receipt=count?characterName()+' heard this'+(count>1?' '+count+' times':''):reads?characterName()+' read the transcript'+(reads>1?' '+reads+' times':''):'';
  status.textContent=media.transcription_pending?'正在转写…':error||receipt;
  status.classList.toggle('voice-error',!!error&&!media.transcription_pending);
  actions.replaceChildren();
  if(!error||media.transcription_pending)return;
  if(!media.recording_missing){
    const retry=veilElement('button','voice-retry',media.transcription_error?'重试识别':'重试发送');
    retry.type='button';retry.onclick=()=>retryVoice(media,wrap);
    actions.append(retry);
  }
  const remove=veilElement('button','voice-delete','删除');
  remove.type='button';remove.setAttribute('aria-label','删除这条语音');
  remove.onclick=async()=>{
    const node=wrap.closest('.msg');
    if(node.dataset.messageId){showMessageDeleteConfirm(node);return}
    if(!media.id.startsWith('local-')&&!media.recording_missing){
      remove.disabled=true;
      const error=await runMessageAction('delete',null,{media_id:media.id});
      if(error){status.textContent=error;remove.disabled=false;return}
    }
    discardVoiceDraft(node);
  };
  actions.append(remove);
}
function createVoiceBubble(kind,text,media){
  const wrap=document.createElement('div');wrap.className='msg-voice';
  const row=document.createElement('div');row.className='voice-player';
  const play=document.createElement('button');play.type='button';play.className='voice-play';play.innerHTML=window.veilIcon('play',16);play.setAttribute('aria-label','播放语音');
  const wave=document.createElement('span');wave.className='voice-wave';wave.setAttribute('aria-hidden','true');
  for(let i=0;i<9;i++){const bar=document.createElement('i');wave.appendChild(bar)}
  const clock=document.createElement('span');clock.className='voice-clock';
  const status=veilElement('span','voice-status');status.setAttribute('role','status');
  const audio=document.createElement('audio');audio.preload='metadata';audio.hidden=true;
  audio.setAttribute('aria-label',kind==='assistant'?(characterName()+' 的语音消息'):'语音消息');
  if(media.localUrl)audio.src=media.localUrl;else if(canLoadChatMedia)window.veilDesktop.mediaUrl(media.filename).then(url=>{audio.src=url}).catch(()=>{});
  bindVoiceClock(clock,audio,media.duration);
  function setPlaying(playing){
    play.innerHTML=window.veilIcon(playing?'pause':'play',16);
    play.setAttribute('aria-label',playing?'暂停语音':'播放语音');
    wrap.classList.toggle('playing',playing);
  }
  function reportListening(state){
    const messageId=kind==='assistant'&&wrap.closest('.msg')?.dataset.messageId;
    if(messageId)window.veilInteractions?.reportVoiceState(messageId,state);
  }
  audio.onended=()=>{setPlaying(false);reportListening('played_complete')};
  play.onclick=async()=>{
    if(!audio.paused){audio.pause();setPlaying(false);return}
    try{
      await audio.play();
      setPlaying(true);
      reportListening('played_partial');
    }catch{
      status.textContent='这段语音播不了';
    }
  };
  row.append(play,wave,clock);wrap.append(row,audio,status);
  const transcript=veilElement('div','voice-transcript',(text||'').trim());
  transcript.hidden=true;wrap.append(transcript);
  if(kind==='user'){
    wrap.append(veilElement('div','voice-actions'));
    updateVoiceMessage(wrap,media);
  }
  return wrap;
}

async function sendVoice(media,retry=false){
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
    if(retry||!findMessageBubble(requestId)){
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
function hideVoiceRecorder(){
  clearInterval(voiceTimer);
  composer.classList.remove('recording');
  if(voiceHold?.dataset)delete voiceHold.dataset.recording;
  $('voice-record-status').hidden=true;
}
async function startVoice(){
  if(voiceRecorder||voicePermissionPending||voiceSending||sending||stopping||stopped)return;
  if(!navigator.mediaDevices?.getUserMedia||typeof MediaRecorder==='undefined'){add('error','这个环境不能录音');return}
  const fromMic=document.activeElement===voiceHold;
  voiceCancelled=false;voicePermissionPending=true;voiceChunks=[];syncComposing(true);setBusy(busy);
  setComposerPanel(null);box.blur();
  try{
    const stream=await navigator.mediaDevices.getUserMedia({audio:{channelCount:1}});voicePermissionPending=false;
    if(voiceCancelled){stream.getTracks().forEach(track=>track.stop());voiceCancelled=false;syncComposing();setBusy(busy);return}
    voiceStream=stream;
    const mime=voiceMime();voiceRecorder=new MediaRecorder(stream,mime?{mimeType:mime}:undefined);voiceStarted=Date.now();
    voiceRecorder.ondataavailable=e=>{if(e.data?.size)voiceChunks.push(e.data)};
    voiceRecorder.onstop=finishVoice;
    voiceRecorder.start();
    const clock=$('voice-record-clock');
    clock.textContent='0:00';$('voice-record-label').textContent='录音中';
    composer.classList.add('recording');
    if(voiceHold?.dataset)voiceHold.dataset.recording='true';
    $('voice-record-status').hidden=false;
    syncComposing();setBusy(busy);
    if(fromMic)sendBtn.focus({preventScroll:true});
    voiceTimer=setInterval(()=>{
      const seconds=Math.floor((Date.now()-voiceStarted)/1000);
      if(seconds>=120){clock.textContent='2:00';stopVoice(false);return}
      clock.textContent=seconds?formatVoiceTime(seconds):'0:00';
    },250);
  }catch(e){voicePermissionPending=false;stopVoiceTracks();voiceRecorder=null;syncComposing();hideVoiceRecorder();setBusy(busy);if(!voiceCancelled)add('error','无法使用麦克风，请在设置里允许');voiceCancelled=false}
}
function stopVoice(cancel){
  if(!voiceRecorder){if(voicePermissionPending)voiceCancelled=true;return}
  if($('voice-record-status').hidden)return;
  voiceCancelled=cancel;
  const returnFocus=[sendBtn,$('voice-record-cancel')].includes(document.activeElement);
  hideVoiceRecorder();
  if(!voiceRecorder.onstop)finishVoice();
  else if(voiceRecorder.state!=='inactive')voiceRecorder.stop();
  if(returnFocus)voiceHold.focus({preventScroll:true});
}
// Chat Completions accepts PCM WAV; if the browser cannot decode its own recording, keep the original for STT.
async function voiceWav(blob){
  try{
    const rate=16000;
    const decoded=await new OfflineAudioContext(1,1,rate).decodeAudioData(await blob.arrayBuffer());
    const channels=Array.from({length:decoded.numberOfChannels},(_,i)=>decoded.getChannelData(i));
    const header=new DataView(new ArrayBuffer(44)),frames=decoded.length;
    for(const [offset,text] of [[0,'RIFF'],[8,'WAVEfmt '],[36,'data']])
      for(let i=0;i<text.length;i++)header.setUint8(offset+i,text.charCodeAt(i));
    for(const [offset,value] of [[4,36+2*frames],[16,16],[24,rate],[28,2*rate],[40,2*frames]])header.setUint32(offset,value,true);
    for(const [offset,value] of [[20,1],[22,1],[32,2],[34,16]])header.setUint16(offset,value,true);
    const pcm=new DataView(new ArrayBuffer(2*frames));
    for(let frame=0;frame<frames;frame++){
      let sample=0;
      for(const channel of channels)sample+=channel[frame];
      sample=Math.max(-1,Math.min(1,sample/channels.length));
      pcm.setInt16(frame*2,Math.round(sample*(sample<0?32768:32767)),true);
    }
    return new Blob([header,pcm],{type:'audio/wav'});
  }catch(_){return blob}
}
async function uploadVoice(blob,duration){
  const dataUrl=await fileAsDataUrl(blob),comma=dataUrl.indexOf(',');
  const payload={mime:blob.type,name:'voice-'+Date.now(),data:dataUrl.slice(comma+1),send_first:true};
  if(Number.isFinite(duration)&&duration>0)payload.duration=duration;
  const r=await api('/api/voice',payload,15000);
  let result={};try{result=await r.json()}catch(e){}
  if(!r.ok||!result.media)throw new Error(result.error||'录音保存失败');
  return result.media;
}
async function finishVoice(){
  stopVoiceTracks();
  clearInterval(voiceTimer);voiceRecorder.onstop=null;
  if(!$('voice-record-status').hidden){$('voice-record-label').textContent='录音已结束';return}
  const duration=Math.min(120,Math.max(1,Math.round((Date.now()-voiceStarted)/1000)));
  const mime=(voiceRecorder.mimeType||voiceChunks[0]?.type||'audio/webm').split(';')[0];
  voiceRecorder=null;
  const chunks=voiceChunks;voiceChunks=[];
  if(voiceCancelled){voiceCancelled=false;syncComposing();setBusy(busy);return}
  const recorded=new Blob(chunks,{type:mime});
  if(!recorded.size){syncComposing();setBusy(busy);add('error','没录到声音，重试');return}
  if(recorded.size>10*1024*1024){syncComposing();setBusy(busy);add('error','录音超过 10 MB，未保存');return}
  voiceSending=true;syncComposing(true);setBusy(busy);
  const blob=await voiceWav(recorded);
  let media;
  try{
    media=await uploadVoice(blob,duration);
    await sendVoice(media);
  }catch{
    if(media&&findVoiceBubble(media.id))return;
    const localUrl=media?null:URL.createObjectURL(blob);
    media||={id:'local-'+newMessageId(),mime:blob.type,kind:'voice',localUrl,duration};
    media.delivery_error||=localUrl?'录音没存上':'语音未确认送达';
    flushRevealQueue();
    const node=scrollIfFollowing(()=>add('user','[voice message]',{time:new Date().toISOString(),media},true));
    if(localUrl){
      node.voiceRecording={blob,duration};
      node.releaseVoicePreview=()=>URL.revokeObjectURL(localUrl);
    }
  }finally{voiceSending=false;syncComposing();setBusy(busy)}
}
async function transcribeVoiceText(mediaId){
  const r=await api('/api/voice/retry',{media_id:mediaId},60000),result=await r.json();
  if(!r.ok&&r.status!==404)throw new Error('转写失败');
  return {...result.media,id:mediaId,transcript:result.transcript,transcription_pending:false,
    transcription_error:result.transcription_error,recording_missing:r.status===404};
}
async function retryVoice(media,wrap,recognizeOnly=false){
  const node=wrap.closest('.msg');
  const actions=wrap.querySelector('.voice-actions'),status=wrap.querySelector('.voice-status');
  actions.querySelectorAll('button').forEach(button=>{button.disabled=true});
  const recognizing=recognizeOnly||!!media.transcription_error;
  status.textContent=recognizing?'正在转写…':'正在发送…';
  try{
    if(recognizing){
      Object.assign(media,await transcribeVoiceText(media.id));
      if(recognizeOnly||!media.transcript||node.dataset.messageId){updateVoiceMessage(wrap,media);return}
    }
    if(node.voiceRecording){
      const {blob,duration}=node.voiceRecording;
      Object.assign(media,await uploadVoice(blob,duration));
      node.dataset.mediaId=media.id;
      delete node.voiceRecording;
    }
    await sendVoice(media,true);
  }catch(error){
    Object.assign(media,error.media);
    if(node.dataset.messageId)media.transcription_error||='转写失败';
    else media.delivery_error||='语音未确认送达';
    updateVoiceMessage(wrap,media);
  }
}
