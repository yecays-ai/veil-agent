import { useEffect, useRef, useState } from "react";

export interface recorderControls {
  startRecording: () => void;
  stopRecording: () => void;
  togglePauseResume: () => void;
  isRecording: boolean;
  isPaused: boolean;
  recordingTime: number;
  mediaRecorder?: MediaRecorder;
}

// The sole session owns its microphone, permission request and timer, including unmount.
const useAudioRecorder = (onError: (error: Error) => void, onRecorded: (blob: Blob) => void): recorderControls => {
  const [isRecording, setIsRecording] = useState(false);
  const [isPaused, setIsPaused] = useState(false);
  const [recordingTime, setRecordingTime] = useState(0);
  const [mediaRecorder, setMediaRecorder] = useState<MediaRecorder>();
  const handlers = useRef({ onError, onRecorded });
  handlers.current = { onError, onRecorded };
  type Session = { recorder?: MediaRecorder; finish?: (error?: Error) => void };
  const session = useRef<Session | null>(null);
  const timer = useRef<ReturnType<typeof setInterval> | undefined>(undefined);

  const stopTimer = () => {
    clearInterval(timer.current);
    timer.current = undefined;
  };
  const startTimer = (elapsed = 0) => {
    stopTimer();
    const start = performance.now();
    timer.current = setInterval(() => setRecordingTime(elapsed + Math.floor((performance.now() - start) / 1000)), 1000);
  };
  useEffect(() => () => {
    const recorder = session.current?.recorder;
    session.current = null;
    stopTimer();
    try { if (recorder && recorder.state !== "inactive") recorder.stop(); }
    finally { recorder?.stream.getTracks().forEach((track) => track.stop()); }
  }, []);

  const startRecording = async () => {
    if (session.current) return;
    const current: Session = {};
    session.current = current;
    let stream: MediaStream | undefined;
    try {
      stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      if (session.current !== current) {
        stream.getTracks().forEach((track) => track.stop());
        return;
      }
      const recorder = current.recorder = new MediaRecorder(stream);
      const chunks: Blob[] = [];
      const finish = current.finish = (error?: Error) => {
        if (session.current !== current) return;
        session.current = null;
        stopTimer();
        recorder.stream.getTracks().forEach((track) => track.stop());
        setMediaRecorder(undefined);
        setIsRecording(false);
        setIsPaused(false);
        setRecordingTime(0);
        const blob = new Blob(chunks, { type: recorder.mimeType || chunks[0]?.type });
        if (error || !blob.size) handlers.current.onError(error || new Error("没有录到声音，请重试。"));
        else handlers.current.onRecorded(blob);
      };
      recorder.addEventListener("dataavailable", (event) => { if (event.data.size) chunks.push(event.data); });
      recorder.addEventListener("stop", () => finish(), { once: true });
      recorder.addEventListener("error", (event) => finish((event as ErrorEvent).error || new Error("录音失败，请重试。")), { once: true });
      recorder.start();
      setMediaRecorder(recorder);
      setIsRecording(true);
      startTimer();
    } catch (error) {
      stream?.getTracks().forEach((track) => track.stop());
      if (session.current === current) {
        const reason = error instanceof Error ? error : new Error(String(error));
        if (current.finish) current.finish(reason);
        else { session.current = null; handlers.current.onError(reason); }
      }
    }
  };
  const stopRecording = () => {
    const current = session.current;
    const recorder = current?.recorder;
    if (!current || !recorder) return;
    try {
      if (recorder.state === "inactive") throw new Error("录音已结束，请重试。");
      recorder.stop();
    } catch (error) { current.finish?.(error instanceof Error ? error : new Error(String(error))); }
    stopTimer();
    setRecordingTime(0);
    setIsRecording(false);
    setIsPaused(false);
  };
  const togglePauseResume = () => {
    const current = session.current;
    const recorder = current?.recorder;
    try {
      if (recorder?.state === "paused") {
        recorder.resume();
        setIsPaused(false);
        startTimer(recordingTime);
      } else if (recorder?.state === "recording") {
        recorder.pause();
        setIsPaused(true);
        stopTimer();
      }
    } catch (error) { current?.finish?.(error instanceof Error ? error : new Error(String(error))); }
  };
  return { startRecording, stopRecording, togglePauseResume, isRecording, isPaused, recordingTime, mediaRecorder };
};

export default useAudioRecorder;
