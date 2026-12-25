import React from "react";
import { createRoot } from "react-dom/client";
import App from "./App.tsx";
import "./index.css";
import "./components/image-crop.css";

class AppErrorBoundary extends React.Component<
  { children: React.ReactNode },
  { error: Error | null }
> {
  state: { error: Error | null } = { error: null };
  static getDerivedStateFromError(error: Error) {
    return { error };
  }
  render() {
    if (!this.state.error) return this.props.children;
    return (
      <div
        className="veil-backdrop w-screen h-[100dvh] flex items-center justify-center p-6"
        style={{ color: "var(--veil-ink)" }}
      >
        <div className="veil-glass-strong max-w-[420px] w-full rounded-[24px] p-6 space-y-3">
          <h2 className="font-editorial text-[22px] font-medium">页面遇到了一点异常</h2>
          <p className="text-[13px] break-words" style={{ color: "var(--veil-ink-secondary)" }}>
            {this.state.error.message || "未知渲染错误"}
          </p>
          <button
            type="button"
            onClick={() => this.setState({ error: null })}
            className="px-4 py-2 rounded-full text-[12.5px] font-medium cursor-pointer"
            style={{ backgroundColor: "var(--veil-accent)", color: "var(--veil-accent-ink)" }}
          >
            恢复页面
          </button>
        </div>
      </div>
    );
  }
}

createRoot(document.getElementById("root")!).render(
  <AppErrorBoundary>
    <App />
  </AppErrorBoundary>,
);
