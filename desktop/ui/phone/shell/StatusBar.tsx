import { useEffect, useState } from "react";
import { Signal, Wifi } from "lucide-react";

function formatClock(d: Date): string {
  return `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
}

export function StatusBar() {
  const [time, setTime] = useState(() => formatClock(new Date()));

  useEffect(() => {
    const id = window.setInterval(() => setTime(formatClock(new Date())), 15000);
    return () => window.clearInterval(id);
  }, []);

  return (
    <header className="phone-status-bar" aria-hidden="true">
      <span>{time}</span>
      <div className="status-island" />
      <div className="status-right">
        <Signal size={14} strokeWidth={2.2} />
        <Wifi size={14} strokeWidth={2.2} />
        <div className="status-battery">
          <div className="status-battery-fill" />
        </div>
      </div>
    </header>
  );
}
