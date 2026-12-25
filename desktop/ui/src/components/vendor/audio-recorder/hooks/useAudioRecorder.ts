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
  const session = useRef<{ recorder?: MediaRecorder } | null>(null);
  const timer = useRef<ReturnType<typeof setInterval> | undefined>(undefined);

  const stopTimer = () => {
    clearInterval(timer.current);
    timer.current = undefined;
  };
  const startTimer = () => {
    stopTimer();
    timer.current = setInterval(() => setRecordingTime((time) => time + 1), 1000);
  };
  useEffect(() => () => {
    const recorder = session.current?.recorder;
    session.current = null;
    stopTimer();
    if (recorder && recorder.state !== "inactive") recorder.stop();
    recorder?.stream.getTracks().forEach((track) => track.stop());
  }, []);

  const startRecording = async () => {
    if (session.current) return;
    const current: { recorder?: MediaRecorder } = {};
    session.current = current;
    let stream: MediaStream | undefined;
    try {
      stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      if (session.current !== current) {
        stream.getTracks().forEach((track) => track.stop());
        return;
      }
      const recorder = current.recorder = new MediaRecorder(stream);
      recorder.addEventListener("dataavailable", (event) => {
        recorder.stream.getTracks().forEach((track) => track.stop());
        if (session.current !== current) return;
        session.current = null;
        stopTimer();
        setMediaRecorder(undefined);
        setIsRecording(false);
        setIsPaused(false);
        setRecordingTime(0);
        handlers.current.onRecorded(event.data);
      }, { once: true });
      recorder.start();
      setMediaRecorder(recorder);
      setIsRecording(true);
      startTimer();
    } catch (error) {
      stream?.getTracks().forEach((track) => track.stop());
      if (session.current === current) {
        session.current = null;
        handlers.current.onError(error instanceof Error ? error : new Error(String(error)));
      }
    }
  };
  const stopRecording = () => {
    const recorder = session.current?.recorder;
    if (!recorder || recorder.state === "inactive") return;
    recorder.stop();
    stopTimer();
    setRecordingTime(0);
    setIsRecording(false);
    setIsPaused(false);
  };
  const togglePauseResume = () => {
    const recorder = session.current?.recorder;
    if (recorder?.state === "paused") {
      recorder.resume();
      setIsPaused(false);
      startTimer();
    } else if (recorder?.state === "recording") {
      recorder.pause();
      setIsPaused(true);
      stopTimer();
    }
  };
  return { startRecording, stopRecording, togglePauseResume, isRecording, isPaused, recordingTime, mediaRecorder };
};

export default useAudioRecorder;
