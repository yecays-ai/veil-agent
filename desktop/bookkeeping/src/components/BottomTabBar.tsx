import React from 'react';
import {
  BarChart3,
  Home,
  Plus,
  ReceiptText,
  Wallet,
} from 'lucide-react';
import { AppTab } from '../types/ledger';

interface BottomTabBarProps {
  activeTab: AppTab;
  onChangeTab: (tab: AppTab) => void;
}

export const BottomTabBar: React.FC<BottomTabBarProps> = ({
  activeTab,
  onChangeTab,
}) => {
  const leftTabs: { id: AppTab; label: string; icon: React.ComponentType<{ className?: string }> }[] = [
    { id: 'home', label: '首页', icon: Home },
    { id: 'records', label: '流水', icon: ReceiptText },
  ];

  const rightTabs: { id: AppTab; label: string; icon: React.ComponentType<{ className?: string }> }[] = [
    { id: 'reports', label: '报表', icon: BarChart3 },
    { id: 'wallet', label: '钱包', icon: Wallet },
  ];

  const renderTab = (tab: {
    id: AppTab;
    label: string;
    icon: React.ComponentType<{ className?: string }>;
  }) => {
    const isActive = activeTab === tab.id;
    const Icon = tab.icon;
    return (
      <button
        key={tab.id}
        type="button"
        onClick={() => onChangeTab(tab.id)}
        aria-current={isActive ? 'page' : undefined}
        className="flex flex-col items-center justify-center min-h-[48px] w-full gap-1 transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#C8645E]/25 rounded-lg"
      >
        <Icon
          className={`w-[20px] h-[20px] transition-colors ${
            isActive
              ? 'text-ledger-ink stroke-[2]'
              : 'text-ledger-ink-muted stroke-[1.6]'
          }`}
        />
        <span
          className={`text-[10px] leading-none tracking-tight whitespace-nowrap transition-colors ${
            isActive ? 'text-ledger-ink font-semibold' : 'text-ledger-ink-muted font-medium'
          }`}
        >
          {tab.label}
        </span>
      </button>
    );
  };

  return (
    <nav
      aria-label="底部主导航"
      className="shrink-0 z-30 bookkeeping-bottom border-t border-ledger-border px-2 pt-1 grid grid-cols-5 items-center"
      style={{ paddingBottom: 'calc(var(--bk-safe-bottom, 0px) + 6px)' }}
    >
      {leftTabs.map(renderTab)}

      <div className="flex items-center justify-center">
        <button
          type="button"
          onClick={() => onChangeTab('add')}
          aria-label="记一笔"
          className={`w-[46px] h-[36px] rounded-[13px] flex items-center justify-center transition-all duration-150 active:scale-95 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-offset-2 focus-visible:ring-[#C8645E] ${
            activeTab === 'add'
              ? 'bg-[#C8645E] text-[#FFFDF9] shadow-[0_6px_16px_-4px_rgba(200,100,94,0.48)]'
              : 'bg-ledger-ink text-ledger-surface-strong hover:bg-ledger-ink-secondary shadow-[0_6px_14px_-6px_rgba(58,49,43,0.42)]'
          }`}
        >
          <Plus className="w-[19px] h-[19px] stroke-[2.15]" />
        </button>
      </div>

      {rightTabs.map(renderTab)}
    </nav>
  );
};
