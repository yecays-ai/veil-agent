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
