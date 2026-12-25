import React, { Suspense } from "react";
import { Mic, Pause, Play, Send, X } from "lucide-react";
import type { recorderControls } from "../hooks/useAudioRecorder";

const LiveAudioVisualizer = React.lazy(async () => {
  const { LiveAudioVisualizer } = await import("../LiveAudioVisualizer");
  return { default: LiveAudioVisualizer };
});

export default function AudioRecorder({ controls, onMic, onCancel }: {
  controls: recorderControls;
  onMic: () => void;
  onCancel: () => void;
}) {
  const { isRecording, isPaused, recordingTime, mediaRecorder, togglePauseResume } = controls;
  const hiddenWhenIdle = isRecording ? "" : "display-none";
  return (
    <div className={`audio-recorder ${isRecording ? "recording" : ""}`} data-testid="audio_recorder">
      <button type="button" className="audio-recorder-mic" onClick={onMic} data-testid="ar_mic"
        title={isRecording ? "发送语音" : "录音"} aria-label={isRecording ? "发送语音" : "录音"}>
        {isRecording ? <><Send size={15}/><span>发送</span></> : <Mic size={17}/>}
      </button>
      <span className={`audio-recorder-timer ${hiddenWhenIdle}`} data-testid="ar_timer">
        {Math.floor(recordingTime / 60)}:{String(recordingTime % 60).padStart(2, "0")}
      </span>
      <span className={`audio-recorder-visualizer ${hiddenWhenIdle}`}>
        {mediaRecorder && (
          <Suspense fallback={null}>
            <LiveAudioVisualizer mediaRecorder={mediaRecorder}
              barColor={getComputedStyle(document.documentElement).getPropertyValue("--veil-accent").trim() || "#a28b6a"} />
          </Suspense>
        )}
      </span>
      <button type="button" className={`audio-recorder-options ${hiddenWhenIdle}`} onClick={togglePauseResume}
        title={isPaused ? "继续录音" : "暂停录音"} aria-label={isPaused ? "继续录音" : "暂停录音"} data-testid="ar_pause">
        {isPaused ? <Play size={16}/> : <Pause size={16}/>}
      </button>
      <button type="button" className={`audio-recorder-options ${hiddenWhenIdle}`} onClick={onCancel}
        title="取消录音" aria-label="取消录音" data-testid="ar_cancel">
        <X size={16}/><span>取消</span>
      </button>
    </div>
  );
}
