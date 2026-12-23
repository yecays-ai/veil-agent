import React, { useEffect, useRef, useState } from 'react';
import { AlertCircle, ArrowLeftRight, ChevronRight, Image as ImageIcon } from 'lucide-react';
import { daysLeftInMonth, formatCurrency } from '../ledger/ledger';
import { MemberId, WalletProfile } from '../types/ledger';
import { CornerWebFiligree, MinimalSpiderMark, SilkHeartMark } from './SpiderMotifs';

interface DualWalletCardProps {
  lanWallet: WalletProfile;
  peterWallet: WalletProfile;
  activeSide: MemberId;
  onFlip: () => void;
  onSelectSide: (side: MemberId) => void;
  onOpenBgPicker: (side: MemberId) => void;
  onOpenBudgetEditor: (side: MemberId) => void;
  onOpenWalletDetail: (side: MemberId) => void;
}

interface SingleCardFaceProps {
  wallet: WalletProfile;
  otherName: string;
  isBack?: boolean;
  isActive: boolean;
  onFlip: () => void;
  onOpenBgPicker: () => void;
  onOpenBudgetEditor: () => void;
  onOpenWalletDetail: () => void;
}

const SingleCardFace: React.FC<SingleCardFaceProps> = ({
  wallet,
  otherName,
  isBack = false,
  isActive,
  onFlip,
  onOpenBgPicker,
  onOpenBudgetEditor,
  onOpenWalletDetail,
}) => {
  const [imgFailed, setImgFailed] = useState(false);

  useEffect(() => {
    setImgFailed(false);
  }, [wallet.background.imageUrl]);

  const remaining = wallet.monthlyBudget - wallet.monthlyExpense;
  const isOverBudget = wallet.monthlyBudget > 0 && remaining < 0;
  const overAmount = Math.abs(remaining);
  const progressRatio =
    wallet.monthlyBudget > 0
      ? Math.min(100, Math.round((wallet.monthlyExpense / wallet.monthlyBudget) * 100))
      : 0;

  const hasImage =
    (wallet.background.kind === 'image' || wallet.background.kind === 'custom') &&
    Boolean(wallet.background.imageUrl) &&
    !imgFailed;

  const fallbackGradient =
    wallet.background.gradientClass ||
    (wallet.id === 'peter'
      ? 'from-[#22344D] via-[#2B3D57] to-[#1A2434]'
      : 'from-[#364954] via-[#405561] to-[#26343D]');

  return (
    <div
      aria-hidden={!isActive}
      inert={!isActive}
      className={`wallet-card-face ${
        isBack ? 'wallet-card-back absolute inset-0' : 'relative'
      } ${
        isActive ? 'pointer-events-auto' : 'pointer-events-none'
      } w-full min-h-[224px] rounded-[26px] overflow-hidden shadow-[0_16px_34px_-14px_rgba(58,45,35,0.28)] select-none`}
    >
      {/* Background Layer */}
      <div className={`absolute inset-0 bg-gradient-to-br ${fallbackGradient}`}>
        {hasImage && (
          <img
            src={wallet.background.imageUrl}
            alt={`${wallet.displayName} 的钱包背景`}
            referrerPolicy="no-referrer"
            onError={() => setImgFailed(true)}
            className="w-full h-full object-cover"
          />
        )}
        {/* Warm measured scrim ensuring high contrast without cold starkness */}
        <div
          className={`absolute inset-0 ${
            hasImage
              ? 'bg-gradient-to-b from-[#1E1916]/38 via-[#1E1916]/28 to-[#1B1613]/72'
              : 'bg-gradient-to-b from-white/[0.04] via-transparent to-[#1B1613]/34'
          }`}
        />
      </div>

      {/* Subtle Spider-Web Corner Filigree */}
      <CornerWebFiligree
        variant={wallet.id}
        className="absolute -top-2 -right-2 w-40 h-40 text-[#FFF8F0]"
      />

      {/* Soft inner warm rim */}
      <div className="pointer-events-none absolute inset-0 rounded-[26px] ring-1 ring-inset ring-[#FFF6EC]/18" />

      {/* Card Content */}
      <div className="relative z-10 flex flex-col justify-between min-h-[224px] px-5 pt-4 pb-5 text-[#FFFDF9]">
        {/* Top Row: Top-left Flip Capsule & Top-right Background Switcher */}
        <div className="flex items-center justify-between -mx-1.5 -mt-1">
          <button
            type="button"
            onClick={onFlip}
            aria-label={`翻转查看 ${otherName} 的钱包`}
            className="min-h-[44px] min-w-[44px] px-1.5 flex items-center justify-start focus-visible:outline-none group"
          >
            <span className="inline-flex items-center gap-1.5 h-7 px-2.5 rounded-full bg-[#FFFDF9]/16 backdrop-blur-md border border-[#FFFDF9]/22 text-[11px] font-medium text-[#FFFDF9] tracking-wide whitespace-nowrap transition-all duration-150 group-hover:bg-[#FFFDF9]/26 group-active:scale-95 group-focus-visible:ring-2 group-focus-visible:ring-white/80">
              <ArrowLeftRight className="w-3 h-3 stroke-[1.85]" />
              <span>{wallet.displayName}</span>
            </span>
          </button>

          <button
            type="button"
            onClick={onOpenBgPicker}
            aria-label={`更换 ${wallet.displayName} 卡面背景`}
            className="min-h-[44px] min-w-[44px] px-1.5 flex items-center justify-end focus-visible:outline-none group"
          >
            <span className="inline-flex items-center justify-center w-7 h-7 rounded-full bg-[#FFFDF9]/14 backdrop-blur-md border border-[#FFFDF9]/20 text-[#FFFDF9]/92 transition-all duration-150 group-hover:bg-[#FFFDF9]/26 group-active:scale-95 group-focus-visible:ring-2 group-focus-visible:ring-white/80">
              <ImageIcon className="w-3.5 h-3.5 stroke-[1.75]" />
            </span>
          </button>
        </div>

        {/* Middle Row: Warm Editorial Serif Balance + Income/Expense */}
        <div className="mt-0.5">
          <div className="flex items-center gap-1.5 text-[11.5px] text-[#FFF8F0]/78 tracking-[0.01em]">
            <span>{wallet.cardTitle}</span>
            {wallet.id === 'peter' ? (
              <MinimalSpiderMark className="w-3 h-3 text-[#F5A8A3]" />
            ) : (
              <SilkHeartMark className="w-3 h-3 text-[#F6D3CE]" />
            )}
          </div>

          <div className="mt-1 flex items-center justify-between gap-2">
            <div className="flex items-baseline min-w-0">
              {wallet.balance < 0 && (
                <span className="font-serif-num text-[26px] leading-none font-semibold text-[#FFFDF9] mr-0.5">
                  −
                </span>
              )}
              <span className="text-[17px] font-medium text-[#FFF8F0]/80 mr-1.5">¥</span>
              <span className="font-serif-num text-[33px] leading-[1.1] font-semibold tracking-[-0.015em] text-[#FFFDF9] truncate">
                {formatCurrency(Math.abs(wallet.balance))}
              </span>
            </div>

            <button
              type="button"
              onClick={onOpenWalletDetail}
              aria-label={wallet.id === 'peter' ? '进入 Peter 的小钱包' : '进入 Lan 账户详情'}
              className="shrink-0 inline-flex items-center gap-0.5 h-7 pl-2.5 pr-1.5 rounded-full bg-[#FFFDF9]/14 backdrop-blur-md border border-[#FFFDF9]/20 text-[11px] font-medium text-[#FFFDF9]/92 hover:bg-[#FFFDF9]/24 active:scale-95 transition-all whitespace-nowrap"
            >
              <span>{wallet.id === 'peter' ? '小钱包' : '钱包详情'}</span>
              <ChevronRight className="w-3 h-3 stroke-[2]" />
            </button>
          </div>

          <div className="mt-3 flex items-center gap-4 text-[11.5px] text-[#FFF8F0]/85 tabular-nums">
            <div className="flex items-center gap-1.5">
              <span className="text-[#FFF8F0]/62">本月收入</span>
              <span className="font-medium text-[#FFFDF9]">
                ¥{formatCurrency(wallet.monthlyIncome)}
              </span>
            </div>
            <span className="h-3 w-px bg-[#FFF8F0]/22" aria-hidden="true" />
            <div className="flex items-center gap-1.5">
              <span className="text-[#FFF8F0]/62">本月支出</span>
              <span className="font-medium text-[#FFFDF9]">
                ¥{formatCurrency(wallet.monthlyExpense)}
              </span>
            </div>
          </div>
        </div>

        {/* Bottom Row: Budget Progress with Delicate Spider/Heart Knob + Days Left */}
        <button
          type="button"
          onClick={onOpenBudgetEditor}
          className="mt-4 w-full text-left pt-2.5 border-t border-[#FFF8F0]/14 group focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-white/70 rounded-lg"
          aria-label="调整本月预算"
        >
          <div className="flex items-center justify-between text-[11px] tabular-nums mb-2">
            {wallet.monthlyBudget <= 0 ? <span>设置本月预算</span> : isOverBudget ? (
              <span className="inline-flex items-center gap-1 text-[#FFBEB9] font-medium">
                <AlertCircle className="w-3 h-3 shrink-0 stroke-[2]" />
                <span>已超支 ¥{formatCurrency(overAmount)}</span>
              </span>
            ) : (
              <span className="text-[#FFF8F0]/88">
                预算还剩{' '}
                <span className="font-medium text-[#FFFDF9]">
                  ¥{formatCurrency(remaining)}
                </span>
              </span>
            )}

            <span className="text-[#FFF8F0]/72">月末剩 {daysLeftInMonth()} 天</span>
          </div>

          {/* Warm Progress Track + Charming Spider/Heart Knob */}
          <div className="relative h-[5px] w-full rounded-full bg-[#FFF8F0]/20 overflow-visible">
            <div
              className={`h-full rounded-full transition-all duration-300 relative ${
                isOverBudget ? 'bg-[#F08882]' : 'bg-[#FFF7EE]/92'
              }`}
              style={{ width: `${Math.max(8, progressRatio)}%` }}
            >
              <span
                className={`absolute right-0 top-1/2 -translate-y-1/2 translate-x-1/2 w-[18px] h-[18px] rounded-full flex items-center justify-center shadow-sm transition-transform group-hover:scale-110 ${
                  isOverBudget
                    ? 'bg-[#FFF5F4] text-[#C85A56] ring-2 ring-[#F08882]/40'
                    : 'bg-[#FFFDF9] text-[#4E4239] ring-2 ring-[#FFF8F0]/30'
                }`}
              >
                {wallet.id === 'peter' ? (
                  <MinimalSpiderMark className="w-2.5 h-2.5" />
                ) : (
                  <SilkHeartMark className="w-2.5 h-2.5 text-[#C8645E]" />
                )}
              </span>
            </div>
          </div>
        </button>
      </div>
    </div>
  );
};

export const DualWalletCard: React.FC<DualWalletCardProps> = ({
  lanWallet,
  peterWallet,
  activeSide,
  onFlip,
  onSelectSide,
  onOpenBgPicker,
  onOpenBudgetEditor,
  onOpenWalletDetail,
}) => {
  const touchStartX = useRef<number | null>(null);

  const handleTouchStart = (e: React.TouchEvent) => {
    touchStartX.current = e.touches[0].clientX;
  };

  const handleTouchEnd = (e: React.TouchEvent) => {
    if (touchStartX.current === null) return;
    const deltaX = e.changedTouches[0].clientX - touchStartX.current;
    touchStartX.current = null;
    if (Math.abs(deltaX) > 48) {
      onFlip();
    }
  };

  return (
    <section aria-label="双人共享钱包卡">
      <div
        className="wallet-perspective"
        onTouchStart={handleTouchStart}
        onTouchEnd={handleTouchEnd}
      >
        <div
          className={`wallet-card-inner ${activeSide === 'peter' ? 'is-flipped' : ''}`}
        >
          {/* Front: Lan */}
          <SingleCardFace
            wallet={lanWallet}
            otherName={peterWallet.displayName}
            isActive={activeSide === 'lan'}
            onFlip={onFlip}
            onOpenBgPicker={() => onOpenBgPicker('lan')}
            onOpenBudgetEditor={() => onOpenBudgetEditor('lan')}
            onOpenWalletDetail={() => onOpenWalletDetail('lan')}
          />

          {/* Back: Peter */}
          <SingleCardFace
            wallet={peterWallet}
            otherName={lanWallet.displayName}
            isBack
            isActive={activeSide === 'peter'}
            onFlip={onFlip}
            onOpenBgPicker={() => onOpenBgPicker('peter')}
            onOpenBudgetEditor={() => onOpenBudgetEditor('peter')}
            onOpenWalletDetail={() => onOpenWalletDetail('peter')}
          />
        </div>
      </div>

      {/* Concise dual-face selector beneath card */}
      <div className="mt-2.5 flex items-center justify-center gap-3">
        <button
          type="button"
          onClick={() => onSelectSide('lan')}
          aria-label="切换到 Lan"
          className="py-1 px-2 flex items-center gap-1.5 text-[11.5px] transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#C8645E]/30 rounded-md"
        >
          <span
            className={`h-[4px] rounded-full transition-all duration-300 ${
              activeSide === 'lan' ? 'w-4 bg-[#C8645E]' : 'w-1.5 bg-[#D8CFC3]'
            }`}
          />
          <span
            className={`transition-colors ${
              activeSide === 'lan' ? 'text-[#332B25] font-medium' : 'text-[#9B9085]'
            }`}
          >
            Lan
          </span>
        </button>

        <span className="text-[10px] text-[#D8CFC3]" aria-hidden="true">
          ·
        </span>

        <button
          type="button"
          onClick={() => onSelectSide('peter')}
          aria-label="切换到 Peter"
          className="py-1 px-2 flex items-center gap-1.5 text-[11.5px] transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#537391]/30 rounded-md"
        >
          <span
            className={`h-[4px] rounded-full transition-all duration-300 ${
              activeSide === 'peter' ? 'w-4 bg-[#537391]' : 'w-1.5 bg-[#D8CFC3]'
            }`}
          />
          <span
            className={`transition-colors ${
              activeSide === 'peter' ? 'text-[#332B25] font-medium' : 'text-[#9B9085]'
            }`}
          >
            Peter
          </span>
        </button>
      </div>
    </section>
  );
};
