import type { ReactNode } from "react";

interface IconProps {
  className?: string;
  active?: boolean;
}

function decorativeIcon(
  render: (active?: boolean) => ReactNode,
  defaultClass = 'w-[19px] h-[19px]',
  viewBox = '0 0 24 24',
) {
  return function Icon({ className = defaultClass, active }: IconProps) {
    return (
      <svg viewBox={viewBox} fill="none" className={className} aria-hidden="true">
        {render(active)}
      </svg>
    );
  };
}

/* Bespoke Veil crescent-arch brand mark */
export const VeilLogoMark = decorativeIcon(() => (
  <>
    <circle cx="14" cy="14" r="10.5" stroke="currentColor" strokeWidth="1.25" opacity="0.85" />
    <path
      d="M17.8 6.4C13.6 7.5 11.2 11.1 11.8 15.2C12.3 18.8 15.1 21.4 18.6 21.9C13.9 23.1 8.8 20.1 7.6 15.3C6.4 10.4 9.5 5.4 14.5 4.4C15.7 4.2 16.8 4.4 17.8 6.4Z"
      fill="currentColor"
      opacity="0.16"
    />
    <path
      d="M16.5 5.6C13.1 7.3 11.2 10.6 11.7 14.4C12.1 17.9 14.4 20.7 17.5 22.1"
      stroke="currentColor"
      strokeWidth="1.25"
      strokeLinecap="round"
    />
  </>
), 'w-6 h-6', '0 0 28 28');

/* Soft stylized Peter companion avatar */
export function PeterAvatar({ className = 'w-9 h-9', src, name = 'Peter' }: IconProps & {
  src?: string | null; name?: string;
}) {
  if (src) return <img src={src} alt={name} className={className + ' object-cover'} />;
  return (
    <svg viewBox="0 0 48 48" fill="none" className={className} aria-label={name}>
      <defs>
        <linearGradient id="peterSuit" x1="6" y1="4" x2="42" y2="44" gradientUnits="userSpaceOnUse">
          <stop offset="0%" stopColor="#C95248" />
          <stop offset="55%" stopColor="#9E3631" />
          <stop offset="100%" stopColor="#2E3A52" />
        </linearGradient>
        <radialGradient id="peterGlow" cx="35%" cy="28%" r="65%">
          <stop offset="0%" stopColor="#F5C7A9" stopOpacity="0.28" />
          <stop offset="100%" stopColor="#1B191C" stopOpacity="0.15" />
        </radialGradient>
      </defs>
      <circle cx="24" cy="24" r="24" fill="url(#peterSuit)" />
      <circle cx="24" cy="24" r="24" fill="url(#peterGlow)" />
      <g stroke="#2A1D21" strokeWidth="0.9" strokeOpacity="0.34">
        <path d="M24 2V46" />
        <path d="M8 8L40 40" />
        <path d="M40 8L8 40" />
        <path d="M12 16C18 19 30 19 36 16" />
        <path d="M9 28C17 25 31 25 39 28" />
      </g>
      <path
        d="M11.8 20.2C14.8 18.6 19.6 20.5 21.3 25.1C18.1 26.8 13.7 25.6 11.8 20.2Z"
        fill="#FAF6EF"
        stroke="#221D1B"
        strokeWidth="2.1"
        strokeLinejoin="round"
      />
      <path
        d="M36.2 20.2C33.2 18.6 28.4 20.5 26.7 25.1C29.9 26.8 34.3 25.6 36.2 20.2Z"
        fill="#FAF6EF"
        stroke="#221D1B"
        strokeWidth="2.1"
        strokeLinejoin="round"
      />
      <circle cx="15.4" cy="22.1" r="1.1" fill="#FFFFFF" opacity="0.9" />
      <circle cx="32.6" cy="22.1" r="1.1" fill="#FFFFFF" opacity="0.9" />
    </svg>
  );
}

/* Soft stylized Lan user avatar */
export const ChatBubbleSoftIcon = decorativeIcon(active => (
  <>
    <path
      d="M4.8 11.7C4.8 7.8 8 4.8 12 4.8C16 4.8 19.2 7.8 19.2 11.7C19.2 15.6 16 18.6 12 18.6C10.7 18.6 9.5 18.3 8.4 17.7L4.8 19L5.8 15.4C5.1 14.3 4.8 13 4.8 11.7Z"
      fill="currentColor"
      fillOpacity={active ? '0.18' : '0.07'}
      stroke="currentColor"
      strokeWidth="1.5"
      strokeLinecap="round"
      strokeLinejoin="round"
    />
    <circle cx="9.2" cy="11.7" r="0.95" fill="currentColor" />
    <circle cx="12" cy="11.7" r="0.95" fill="currentColor" />
    <circle cx="14.8" cy="11.7" r="0.95" fill="currentColor" />
  </>
));

export const FavoritesSoftIcon = decorativeIcon(active => (
  <>
    <path
      d="M12 4.6L14.2 9.1L19.2 9.8L15.6 13.3L16.5 18.2L12 15.8L7.5 18.2L8.4 13.3L4.8 9.8L9.8 9.1L12 4.6Z"
      fill="currentColor"
      fillOpacity={active ? '0.22' : '0.07'}
      stroke="currentColor"
      strokeWidth="1.45"
      strokeLinejoin="round"
    />
  </>
));

export const JournalSoftIcon = decorativeIcon(active => (
  <>
    <rect
      x="5"
      y="4.25"
      width="14"
      height="15.5"
      rx="4"
      fill="currentColor"
      fillOpacity={active ? '0.18' : '0.06'}
      stroke="currentColor"
      strokeWidth="1.5"
    />
    <path d="M9 10H15M9 13.8H13.5" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" />
  </>
));

export const ActivityPulseSoftIcon = decorativeIcon(active => (
  <>
    <rect
      x="4.2"
      y="5.2"
      width="15.6"
      height="13.6"
      rx="4"
      fill="currentColor"
      fillOpacity={active ? '0.18' : '0.06'}
      stroke="currentColor"
      strokeWidth="1.45"
    />
    <path
      d="M6.8 12.2H9.3L10.9 8.7L13.1 15.2L14.8 11.4H17.2"
      stroke="currentColor"
      strokeWidth="1.55"
      strokeLinecap="round"
      strokeLinejoin="round"
    />
  </>
));

export const BrainSoftIcon = decorativeIcon(active => (
  <>
    <path
      d="M12 4.5C9.5 4.5 7.5 6.3 7.3 8.7C5.8 9.2 4.8 10.6 4.8 12.3C4.8 14.3 6.3 15.9 8.2 16.1C8.8 18 10.3 19.3 12 19.3C13.7 19.3 15.2 18 15.8 16.1C17.7 15.9 19.2 14.3 19.2 12.3C19.2 10.6 18.2 9.2 16.7 8.7C16.5 6.3 14.5 4.5 12 4.5Z"
      fill="currentColor"
      fillOpacity={active ? '0.18' : '0.06'}
      stroke="currentColor"
      strokeWidth="1.5"
      strokeLinejoin="round"
    />
    <path d="M12 7.8V16" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" />
  </>
));

export const VaultSoftIcon = decorativeIcon(active => (
  <>
    <path
      d="M5.75 7.4C5.75 6 6.85 5 8.25 5H15.75C17.15 5 18.25 6 18.25 7.4V18.8L12 15.5L5.75 18.8V7.4Z"
      fill="currentColor"
      fillOpacity={active ? '0.18' : '0.06'}
      stroke="currentColor"
      strokeWidth="1.5"
      strokeLinejoin="round"
    />
  </>
));

export const LedgerSoftIcon = decorativeIcon(active => (
  <>
    <rect
      x="4.2"
      y="6.2"
      width="15.6"
      height="11.6"
      rx="3.4"
      fill="currentColor"
      fillOpacity={active ? '0.18' : '0.06'}
      stroke="currentColor"
      strokeWidth="1.5"
    />
    <circle cx="15" cy="12" r="1.2" fill="currentColor" />
  </>
));

export const ProfileSoftIcon = decorativeIcon(active => (
  <>
    <circle
      cx="12"
      cy="8.6"
      r="3.4"
      fill="currentColor"
      fillOpacity={active ? '0.2' : '0.07'}
      stroke="currentColor"
      strokeWidth="1.5"
    />
    <path
      d="M6 18.6C6.7 15.6 9.1 14 12 14C14.9 14 17.3 15.6 18 18.6"
      stroke="currentColor"
      strokeWidth="1.5"
      strokeLinecap="round"
    />
  </>
));

export const SettingsSoftIcon = decorativeIcon(active => (
  <>
    <path d="M5 8.5H19M5 15.5H19" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" />
    <circle
      cx="9.5"
      cy="8.5"
      r="2.2"
      fill={active ? 'currentColor' : 'var(--veil-surface-strong)'}
      stroke="currentColor"
      strokeWidth="1.5"
    />
    <circle
      cx="14.5"
      cy="15.5"
      r="2.2"
      fill={active ? 'currentColor' : 'var(--veil-surface-strong)'}
      stroke="currentColor"
      strokeWidth="1.5"
    />
  </>
));

export const McpPlugSoftIcon = decorativeIcon(active => (
  <>
    <path d="M9.2 4.8V8.2M14.8 4.8V8.2" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" />
    <path
      d="M7 8.4H17V11.6C17 14.3 14.8 16.4 12 16.4C9.2 16.4 7 14.3 7 11.6V8.4Z"
      fill="currentColor"
      fillOpacity={active ? '0.2' : '0.07'}
      stroke="currentColor"
      strokeWidth="1.5"
      strokeLinejoin="round"
    />
    <path d="M12 16.4V19.4" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" />
  </>
));

export const SystemTerminalSoftIcon = decorativeIcon(active => (
  <>
    <rect
      x="4.2"
      y="5.2"
      width="15.6"
      height="13.6"
      rx="3.8"
      fill="currentColor"
      fillOpacity={active ? '0.18' : '0.06'}
      stroke="currentColor"
      strokeWidth="1.5"
    />
    <path
      d="M8.4 10L10.8 12L8.4 14M12.6 14H15.6"
      stroke="currentColor"
      strokeWidth="1.5"
      strokeLinecap="round"
      strokeLinejoin="round"
    />
  </>
));

/* 10 Distinct Custom Icons for Unified Message Action Menu */
export const RequestReplyStarIcon = decorativeIcon(active => (
  <>
    <path
      d="M11 2.8C11.8 7.1 14.5 9.8 18.8 10.6C14.5 11.4 11.8 14.1 11 18.4C10.2 14.1 7.5 11.4 3.2 10.6C7.5 9.8 10.2 7.1 11 2.8Z"
      stroke="currentColor"
      strokeWidth="1.45"
      strokeLinejoin="round"
      fill="currentColor"
      fillOpacity={active ? '0.26' : '0.07'}
    />
    <circle cx="16.8" cy="5.2" r="1.15" fill="currentColor" opacity="0.7" />
  </>
), 'w-[19px] h-[19px]', '0 0 22 22');

export const StickerPackIcon = decorativeIcon(() => (
  <>
    <circle cx="12" cy="12" r="8.5" stroke="currentColor" strokeWidth="1.5" fill="currentColor" fillOpacity="0.06" />
    <circle cx="9.2" cy="10.2" r="1" fill="currentColor" />
    <circle cx="14.8" cy="10.2" r="1" fill="currentColor" />
    <path d="M8.8 14.2C9.8 15.6 11 16.2 12 16.2C13 16.2 14.2 15.6 15.2 14.2" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" />
  </>
), 'w-6 h-6');

export const MediaFileIcon = decorativeIcon(() => (
  <>
    <rect x="4" y="5" width="16" height="14" rx="3.5" stroke="currentColor" strokeWidth="1.5" fill="currentColor" fillOpacity="0.06" />
    <circle cx="9" cy="9.5" r="1.3" fill="currentColor" opacity="0.7" />
    <path d="M5.5 16.5L10 12L13.2 15L15.6 12.6L18.8 16.5" stroke="currentColor" strokeWidth="1.45" strokeLinecap="round" strokeLinejoin="round" />
  </>
), 'w-6 h-6');

export const TransferTrayIcon = decorativeIcon(() => (
  <>
    <rect x="3.8" y="5.8" width="16.4" height="12.4" rx="3.4" stroke="currentColor" strokeWidth="1.5" fill="currentColor" fillOpacity="0.06" />
    <path d="M8.5 10.2H15.5M13.3 8L15.5 10.2L13.3 12.4" stroke="currentColor" strokeWidth="1.45" strokeLinecap="round" strokeLinejoin="round" />
    <path d="M15.5 14.4H8.5M10.7 12.2L8.5 14.4L10.7 16.6" stroke="currentColor" strokeWidth="1.45" strokeLinecap="round" strokeLinejoin="round" opacity="0.6" />
  </>
), 'w-6 h-6');

export const GiftTrayIcon = decorativeIcon(() => (
  <>
    <rect x="4.5" y="9.5" width="15" height="10" rx="2.8" stroke="currentColor" strokeWidth="1.5" fill="currentColor" fillOpacity="0.06" />
    <path d="M12 9.5V19.5M4.5 12.8H19.5" stroke="currentColor" strokeWidth="1.4" />
    <path d="M12 9.5C12 6.8 9.2 5 7.6 6.2C6.4 7.1 7.6 9.5 12 9.5ZM12 9.5C12 6.8 14.8 5 16.4 6.2C17.6 7.1 16.4 9.5 12 9.5Z" stroke="currentColor" strokeWidth="1.45" strokeLinejoin="round" />
  </>
), 'w-6 h-6');

export const WhisperEnvelopeIcon = decorativeIcon(() => (
  <>
    <rect x="4" y="6.2" width="16" height="11.6" rx="3" stroke="currentColor" strokeWidth="1.5" fill="currentColor" fillOpacity="0.06" />
    <path d="M5.2 7.8L12 12.8L18.8 7.8" stroke="currentColor" strokeWidth="1.45" strokeLinecap="round" strokeLinejoin="round" />
    <circle cx="12" cy="12.8" r="1.4" fill="currentColor" />
  </>
), 'w-6 h-6');

export const CoinDecisionIcon = decorativeIcon(() => (
  <>
    <rect x="4.5" y="4.5" width="15" height="15" rx="4.2" stroke="currentColor" strokeWidth="1.5" fill="currentColor" fillOpacity="0.06" />
    <circle cx="9.2" cy="9.2" r="1.2" fill="currentColor" />
    <circle cx="14.8" cy="9.2" r="1.2" fill="currentColor" />
    <circle cx="12" cy="12" r="1.2" fill="currentColor" />
    <circle cx="9.2" cy="14.8" r="1.2" fill="currentColor" />
    <circle cx="14.8" cy="14.8" r="1.2" fill="currentColor" />
  </>
), 'w-6 h-6');

const glyphs = {
  gemini: (
    <>
      <path d="M9 1.8C9.7 5.8 12.2 8.3 16.2 9C12.2 9.7 9.7 12.2 9 16.2C8.3 12.2 5.8 9.7 1.8 9C5.8 8.3 8.3 5.8 9 1.8Z" fill="currentColor" />
    </>
  ),
  claude: (
    <>
      <path d="M9 2.2V15.8M2.2 9H15.8M4.2 4.2L13.8 13.8M13.8 4.2L4.2 13.8" stroke="currentColor" strokeWidth="1.55" strokeLinecap="round" />
    </>
  ),
  gpt: (
    <>
      <circle cx="9" cy="9" r="5.8" stroke="currentColor" strokeWidth="1.45" />
      <path d="M9 3.2C11.4 5.2 11.4 12.8 9 14.8M9 3.2C6.6 5.2 6.6 12.8 9 14.8M3.6 9H14.4" stroke="currentColor" strokeWidth="1.2" />
    </>
  ),
  grok: (
    <>
    <circle cx="9" cy="9" r="5.6" stroke="currentColor" strokeWidth="1.5" />
    <path d="M5.2 12.8L13.4 4.6" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" />
    </>
  ),
};

/* Model brand glyphs */
export function ModelBrandIcon({
  iconKey,
  className = 'w-3.5 h-3.5',
}: {
  iconKey: 'gemini' | 'claude' | 'gpt' | 'grok';
  className?: string;
}) {
  return (
    <svg viewBox="0 0 18 18" fill="none" className={className} aria-hidden="true">
      {glyphs[iconKey] || glyphs.grok}
    </svg>
  );
}

export function SendSoftIcon({ className = 'w-4 h-4' }: IconProps) {
  return (
    <svg viewBox="0 0 20 20" fill="none" className={`${className} -translate-x-[0.5px] translate-y-[0.5px]`} aria-hidden="true">
      <path d="M3.4 9.6L16.3 3.7C16.9 3.4 17.5 4 17.2 4.6L11.4 17.4C11.1 18 10.2 17.9 10 17.3L8.5 12.2L3.5 10.7C2.9 10.5 2.8 9.8 3.4 9.6Z" fill="currentColor" />
    </svg>
  );
}

export const TranslateSoftIcon = decorativeIcon(() => (
  <>
    <path d="M3.5 5.5H11.5M7.5 3.5V5.5M5.2 5.5C5.7 8.4 7.5 10.7 10.3 12.2M9.8 5.5C9.1 8.5 7.2 10.9 4.2 12.5" stroke="currentColor" strokeWidth="1.45" strokeLinecap="round" strokeLinejoin="round" />
    <path d="M11.6 15.8L14.2 9.4L16.8 15.8M12.4 13.8H16" stroke="currentColor" strokeWidth="1.45" strokeLinecap="round" strokeLinejoin="round" />
  </>
), 'w-4 h-4', '0 0 20 20');

export function SparkFlameIcon({ className = 'w-3.5 h-3.5', active = true }: IconProps) {
  return (
    <svg viewBox="0 0 24 24" fill="none" className={className} aria-hidden="true">
      <path
        d="M12 2c.8 3 3.8 4.5 5.5 7 .6-.6.8-1.4.9-2.1C20.4 9.4 21 11.5 21 14a9 8 0 0 1-18 0c0-2.6 1.2-4.9 3.4-7.1 0 1.6.5 2.5 1.2 3C8 7.2 11 5.3 12 2Z"
        fill={active ? '#FF5A24' : '#9B9BA3'}
      />
      <path
        d="M12.1 12c1.1 2.3 4 3.5 4 5.8a4.1 4.1 0 0 1-8.2 0c0-2.1 2.7-3.6 4.2-5.8Z"
        fill={active ? '#FFC95C' : '#D0D0D6'}
      />
    </svg>
  );
}
