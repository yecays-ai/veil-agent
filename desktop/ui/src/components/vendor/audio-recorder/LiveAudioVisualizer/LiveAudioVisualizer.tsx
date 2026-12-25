import { useEffect, useRef } from "react";
import { calculateBarData, draw } from "./utils";

export function LiveAudioVisualizer({ mediaRecorder, barColor }: { mediaRecorder: MediaRecorder; barColor: string }) {
  const canvasRef = useRef<HTMLCanvasElement>(null);

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const context = new AudioContext();
    const analyser = context.createAnalyser();
    analyser.fftSize = 512;
    analyser.minDecibels = -80;
    analyser.maxDecibels = -10;
    analyser.smoothingTimeConstant = 0.4;
    const source = context.createMediaStreamSource(mediaRecorder.stream);
    source.connect(analyser);
    const data = new Uint8Array(analyser.frequencyBinCount);
    let frame = 0;
    const report = () => {
      cancelAnimationFrame(frame);
      if (mediaRecorder.state === "recording") {
        analyser.getByteFrequencyData(data);
        draw(calculateBarData(data, canvas.width, 2, 2), canvas, 2, 2, "transparent", barColor);
        frame = requestAnimationFrame(report);
      } else if (mediaRecorder.state === "paused") {
        data.fill(0);
        draw(calculateBarData(data, canvas.width, 2, 2), canvas, 2, 2, "transparent", barColor);
      }
    };
    report();
    mediaRecorder.addEventListener("pause", report);
    mediaRecorder.addEventListener("resume", report);
    mediaRecorder.addEventListener("stop", report);
    return () => {
      cancelAnimationFrame(frame);
      mediaRecorder.removeEventListener("pause", report);
      mediaRecorder.removeEventListener("resume", report);
      mediaRecorder.removeEventListener("stop", report);
      source.disconnect();
      analyser.disconnect();
      if (context.state !== "closed") void context.close();
    };
  }, [mediaRecorder, barColor]);

  return <canvas ref={canvasRef} width={140} height={30} style={{ aspectRatio: "unset" }} />;
}
