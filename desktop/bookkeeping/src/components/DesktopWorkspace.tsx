import {Segmented} from './Segmented';
import type {ReactNode} from 'react';
import {Plus, Settings, Smartphone, X} from 'lucide-react';
import {currentMonthKey, shiftMonth} from '../ledger/ledger';
import type {AppTab} from '../types/ledger';

type Center = 'home' | 'records' | 'reports';

interface DesktopWorkspaceProps {
  bookName: string;
  headline: ReactNode;
  apiLink: ReactNode;
  cards: ReactNode;
  accounts: ReactNode;
  pocket: ReactNode;
  center: Center;
  children: ReactNode;
  drawerTitle?: string;
  drawer: ReactNode;
  navigate: (tab: AppTab) => void;
  onClose: () => void;
  onSwitchToPhonePreview: () => void;
}

export function DesktopWorkspace({
  bookName, headline, apiLink, cards, accounts, pocket, center, children,
  drawerTitle, drawer, navigate, onClose, onSwitchToPhonePreview,
}: DesktopWorkspaceProps) {
  return (
    <div className="relative h-dvh w-full bookkeeping-page flex flex-col overflow-hidden">
      <header className="shrink-0 z-30 h-[62px] bookkeeping-top backdrop-blur-xl border-b border-ledger-border">
        <div className="max-w-[1400px] h-full mx-auto px-6 flex items-center justify-between gap-4">
          <div className="flex items-center gap-3 min-w-0">
            <span className="text-[16px] font-semibold text-ledger-ink tracking-[-0.015em] whitespace-nowrap">
              {bookName}
            </span>
            <span className="h-3.5 w-px bg-[#DFD5C7]" aria-hidden="true" />
            {headline}
          </div>

          <div className="flex items-center gap-2.5 shrink-0">
            {apiLink}

            <button
              type="button"
              onClick={() => navigate('add')}
              className="h-9 px-4 rounded-full bg-ledger-ink text-ledger-surface-strong text-[12.5px] font-medium inline-flex items-center gap-1.5 hover:bg-ledger-ink-secondary active:scale-[0.98] shadow-[0_6px_16px_-6px_rgba(58,49,43,0.4)] transition-all whitespace-nowrap"
            >
              <Plus className="w-4 h-4 stroke-[2.2]" />
              <span>记一笔</span>
            </button>

            <button
              type="button"
              onClick={onSwitchToPhonePreview}
              aria-label="切换到手机预览"
              className="h-9 px-3 rounded-full bg-ledger-surface-muted text-ledger-ink-secondary text-[12px] font-medium inline-flex items-center gap-1.5 hover:bg-ledger-border hover:text-ledger-ink transition-colors whitespace-nowrap"
            >
              <Smartphone className="w-3.5 h-3.5 stroke-[1.8]" />
              <span>手机预览</span>
            </button>

            <button
              type="button"
              onClick={() => navigate('settings')}
              aria-label="打开设置"
              className="w-9 h-9 rounded-full bg-ledger-surface-strong border border-ledger-border text-ledger-ink-secondary flex items-center justify-center hover:bg-ledger-shell-solid hover:text-ledger-ink active:scale-95 transition-all"
            >
              <Settings className="w-[17.5px] h-[17.5px] stroke-[1.75]" />
            </button>
          </div>
        </div>
      </header>

      <div className="flex-1 min-h-0 overflow-hidden">
        <div className="max-w-[1400px] h-full mx-auto px-6 py-5 grid grid-cols-12 gap-5">
          <aside className="col-span-4 xl:col-span-3 h-full overflow-y-auto overscroll-contain no-scrollbar space-y-4 pb-8">
            {cards}
            <div id="wallet-lan" tabIndex={-1}>{accounts}</div>
          </aside>

          <main className="col-span-4 xl:col-span-5 h-full flex flex-col min-h-0">
            <div className="shrink-0 mb-3.5 flex items-center justify-between gap-2">
              <Segmented<Center> label="主视图切换" value={center} onChange={navigate}
                className="inline-flex items-center p-1 rounded-[13px] bg-ledger-surface-muted"
                buttonClass="px-4 py-1.5 rounded-[10px] text-[12.5px]"
                options={[
                  {id: 'home', label: '本月总览'},
                  {id: 'records', label: '双人流水'},
                  {id: 'reports', label: '收支报表'},
                ]} />
              {center === 'home' && (
                <span className="text-[11.5px] text-ledger-ink-muted tabular-nums">{shiftMonth(currentMonthKey()).label}</span>
              )}
            </div>

            <div className="flex-1 min-h-0 overflow-y-auto overscroll-contain no-scrollbar pb-8">
              <div className={center === 'home' ? 'space-y-4' : '-mx-4'}>{children}</div>
            </div>
          </main>

          <aside id="wallet-peter" tabIndex={-1} className="col-span-4 xl:col-span-4 h-full overflow-y-auto overscroll-contain no-scrollbar pb-8">
            {pocket}
          </aside>
        </div>
      </div>

      <div
        style={{display: drawerTitle ? undefined : 'none'}}
        className="absolute inset-0 z-40 flex justify-end"
        role="dialog"
        aria-modal="true"
        aria-label={drawerTitle}
      >
        <div
          className="absolute inset-0 bg-[#231D19]/30 backdrop-blur-[2px] animate-backdrop"
          onClick={onClose}
        />

        <div className="relative z-10 w-[430px] max-w-full h-full bookkeeping-page [--bookkeeping-page-alpha:1] [--bookkeeping-alpha:1] border-l border-ledger-border shadow-2xl flex flex-col overflow-hidden">
          <div className="shrink-0 h-[56px] px-4 flex items-center justify-between border-b border-ledger-surface-muted bookkeeping-top">
            <h2 className="text-[15.5px] font-semibold text-ledger-ink">
              {drawerTitle}
            </h2>
            <button
              type="button"
              onClick={onClose}
              aria-label="关闭抽屉"
              className="w-9 h-9 rounded-full flex items-center justify-center text-ledger-ink-secondary hover:bg-ledger-surface-muted transition-colors"
            >
              <X className="w-4.5 h-4.5 stroke-[1.9]" />
            </button>
          </div>

          <div className="flex-1 min-h-0 overflow-y-auto overscroll-contain no-scrollbar">
            {drawer}
          </div>
        </div>
      </div>
    </div>
  );
}
