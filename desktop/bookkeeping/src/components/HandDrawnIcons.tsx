import React from 'react';
import { CategoryIconId } from '../types/ledger';

export const CATEGORY_ICON_OPTIONS: { id: CategoryIconId; name: string }[] = [
  { id: 'bowl', name: '餐饮' },
  { id: 'coffee', name: '饮品' },
  { id: 'tote', name: '日用' },
  { id: 'ticket', name: '约会' },
  { id: 'metro', name: '出行' },
  { id: 'charm', name: '制品' },
  { id: 'gift', name: '礼物' },
  { id: 'shirt', name: '服饰' },
  { id: 'home_heart', name: '居家' },
  { id: 'camera', name: '摄影' },
  { id: 'pen', name: '约稿' },
  { id: 'pouch', name: '入账' },
  { id: 'gem', name: 'API' },
];

/**
 * 12 hand-drawn warm editorial category icons with soft watercolor offset washes.
 */
export const WarmCategoryIcon: React.FC<{
  iconId?: CategoryIconId;
  className?: string;
}> = ({ iconId = 'tote', className = 'w-[22px] h-[22px]' }) => {
  switch (iconId) {
    case 'bowl':
      return (
        <svg viewBox="0 0 28 28" fill="none" className={className} aria-hidden="true">
          <path d="M5.5 13.5h17c0 5-3.6 8.5-8.5 8.5s-8.5-3.5-8.5-8.5Z" fill="#F5D7C6" />
          <path
            d="M5.5 13.5h17c0 4.8-3.6 8.2-8.5 8.2s-8.5-3.4-8.5-8.2Z"
            stroke="#5C443C"
            strokeWidth="1.5"
            strokeLinejoin="round"
          />
          <path
            d="M8 13.5a6 6 0 0 1 12 0"
            stroke="#5C443C"
            strokeWidth="1.45"
            strokeLinecap="round"
          />
          <path
            d="M11.5 6.8c0 1.1.8 1.5.8 2.4M16 6.8c0 1.1.8 1.5.8 2.4"
            stroke="#C8645E"
            strokeWidth="1.35"
            strokeLinecap="round"
          />
        </svg>
      );

    case 'coffee':
      return (
        <svg viewBox="0 0 28 28" fill="none" className={className} aria-hidden="true">
          <rect x="6" y="10.5" width="13" height="12" rx="4" fill="#F0D8CE" />
          <path
            d="M6.5 11.5h12v7.2a4.3 4.3 0 0 1-4.3 4.3h-3.4a4.3 4.3 0 0 1-4.3-4.3v-7.2Z"
            stroke="#5C443C"
            strokeWidth="1.5"
            strokeLinejoin="round"
          />
          <path
            d="M18.5 13h2.1a2.4 2.4 0 0 1 0 4.8h-2.1"
            stroke="#5C443C"
            strokeWidth="1.5"
            strokeLinecap="round"
          />
          <path
            d="M10.2 8.2c0-1.2 1-1.6 1-2.7M14.3 8.2c0-1.2 1-1.6 1-2.7"
            stroke="#C8645E"
            strokeWidth="1.35"
            strokeLinecap="round"
          />
        </svg>
      );

    case 'tote':
      return (
        <svg viewBox="0 0 28 28" fill="none" className={className} aria-hidden="true">
          <path d="M7.2 10.5h14l1 12.2H6.2l1-12.2Z" fill="#EFE4D2" />
          <path
            d="M7.4 10.2h13.2l.9 11.1a1.5 1.5 0 0 1-1.5 1.6H8a1.5 1.5 0 0 1-1.5-1.6l.9-11.1Z"
            stroke="#5C443C"
            strokeWidth="1.5"
            strokeLinejoin="round"
          />
          <path
            d="M10.8 10.2V8.6a3.2 3.2 0 0 1 6.4 0v1.6"
            stroke="#5C443C"
            strokeWidth="1.5"
            strokeLinecap="round"
          />
          <path
            d="M11.6 15.2h4.8"
            stroke="#5B7FA3"
            strokeWidth="1.45"
            strokeLinecap="round"
          />
        </svg>
      );

    case 'ticket':
      return (
        <svg viewBox="0 0 28 28" fill="none" className={className} aria-hidden="true">
          <rect x="4.5" y="8" width="19" height="12.5" rx="3" fill="#F4D7D5" />
          <path
            d="M5 9.8A1.8 1.8 0 0 1 6.8 8h14.4A1.8 1.8 0 0 1 23 9.8v2.3a2 2 0 0 0 0 3.8v2.3a1.8 1.8 0 0 1-1.8 1.8H6.8A1.8 1.8 0 0 1 5 18.2v-2.3a2 2 0 0 0 0-3.8V9.8Z"
            stroke="#5C443C"
            strokeWidth="1.5"
            strokeLinejoin="round"
          />
          <path
            d="M11 8.5v11"
            stroke="#5C443C"
            strokeWidth="1.2"
            strokeDasharray="2 2"
            strokeOpacity="0.45"
          />
          <path
            d="M16.8 16.4s-2.6-1.6-2.6-3.2c0-.8.6-1.4 1.3-1.4.6 0 1 .3 1.3.8.3-.5.7-.8 1.3-.8.7 0 1.3.6 1.3 1.4 0 1.6-2.6 3.2-2.6 3.2Z"
            fill="#C8645E"
          />
        </svg>
      );

    case 'metro':
      return (
        <svg viewBox="0 0 28 28" fill="none" className={className} aria-hidden="true">
          <rect x="7.5" y="6" width="13.5" height="14.5" rx="4" fill="#D5E2EE" />
          <rect
            x="7.2"
            y="5.5"
            width="13.6"
            height="14.8"
            rx="3.8"
            stroke="#46586B"
            strokeWidth="1.5"
          />
          <path d="M7.5 13h13" stroke="#46586B" strokeWidth="1.4" />
          <circle cx="10.8" cy="16.8" r="1.1" fill="#46586B" />
          <circle cx="17.2" cy="16.8" r="1.1" fill="#46586B" />
          <path
            d="M10.2 20.5 8.5 23M17.8 20.5 19.5 23"
            stroke="#46586B"
            strokeWidth="1.4"
            strokeLinecap="round"
          />
        </svg>
      );

    case 'charm':
      return (
        <svg viewBox="0 0 28 28" fill="none" className={className} aria-hidden="true">
          {/* Cute bear/merch charm inspired by 制品 */}
          <circle cx="9.2" cy="9.5" r="2.7" fill="#F5DFC2" stroke="#5C443C" strokeWidth="1.4" />
          <circle cx="18.8" cy="9.5" r="2.7" fill="#F5DFC2" stroke="#5C443C" strokeWidth="1.4" />
          <circle cx="14" cy="15.2" r="6.4" fill="#F6E3C8" stroke="#5C443C" strokeWidth="1.5" />
          <circle cx="11.8" cy="14.5" r="0.95" fill="#5C443C" />
          <circle cx="16.2" cy="14.5" r="0.95" fill="#5C443C" />
          <path
            d="M12.6 17.2c.8.7 2 .7 2.8 0"
            stroke="#C8645E"
            strokeWidth="1.35"
            strokeLinecap="round"
          />
        </svg>
      );

    case 'gift':
      return (
        <svg viewBox="0 0 28 28" fill="none" className={className} aria-hidden="true">
          <rect x="6" y="11" width="16" height="11" rx="2.5" fill="#F4D7D5" />
          <rect
            x="5.8"
            y="10.5"
            width="16.4"
            height="11.5"
            rx="2.4"
            stroke="#5C443C"
            strokeWidth="1.5"
          />
          <path d="M14 10.5V22M5.8 14.8h16.4" stroke="#C8645E" strokeWidth="1.45" />
          <path
            d="M14 10.5c-1-2.8-4.2-3.4-4.2-1.4 0 1.4 2.2 1.4 4.2 1.4Zm0 0c1-2.8 4.2-3.4 4.2-1.4 0 1.4-2.2 1.4-4.2 1.4Z"
            stroke="#C8645E"
            strokeWidth="1.4"
            strokeLinejoin="round"
          />
        </svg>
      );

    case 'shirt':
      return (
        <svg viewBox="0 0 28 28" fill="none" className={className} aria-hidden="true">
          <path
            d="M10 7.2 6 9.5l2 4 2.2-1.1V21h7.6v-8.6L20 13.5l2-4-4-2.3a4 4 0 0 1-8 0Z"
            fill="#EAE0EE"
            stroke="#5A4B63"
            strokeWidth="1.5"
            strokeLinejoin="round"
          />
        </svg>
      );

    case 'home_heart':
      return (
        <svg viewBox="0 0 28 28" fill="none" className={className} aria-hidden="true">
          <path d="M6.5 13.2 14 6.8l7.5 6.4v8.3h-15v-8.3Z" fill="#EFE4D2" />
          <path
            d="M5.5 13.5 14 6.5l8.5 7M7.5 12.2v9.3h13v-9.3"
            stroke="#5C443C"
            strokeWidth="1.5"
            strokeLinecap="round"
            strokeLinejoin="round"
          />
          <path
            d="M14 18.6s-2.4-1.5-2.4-3c0-.8.6-1.3 1.2-1.3.5 0 .9.3 1.2.7.3-.4.7-.7 1.2-.7.6 0 1.2.5 1.2 1.3 0 1.5-2.4 3-2.4 3Z"
            fill="#C8645E"
          />
        </svg>
      );

    case 'camera':
      return (
        <svg viewBox="0 0 28 28" fill="none" className={className} aria-hidden="true">
          <rect x="5" y="9.2" width="18.5" height="12" rx="3.2" fill="#D5EAE0" />
          <path
            d="M5 11.4A2.2 2.2 0 0 1 7.2 9.2h2.6l1.3-2h5.8l1.3 2h2.6A2.2 2.2 0 0 1 23 11.4v7.6a2.2 2.2 0 0 1-2.2 2.2H7.2A2.2 2.2 0 0 1 5 19v-7.6Z"
            stroke="#3B6253"
            strokeWidth="1.5"
            strokeLinejoin="round"
          />
          <circle cx="14" cy="15.1" r="3.2" stroke="#3B6253" strokeWidth="1.5" />
          <circle cx="19.3" cy="12" r="0.9" fill="#3B6253" />
        </svg>
      );

    case 'pen':
      return (
        <svg viewBox="0 0 28 28" fill="none" className={className} aria-hidden="true">
          <path d="M14 5.5 20.5 15 16.5 22h-5l-4-7L14 5.5Z" fill="#F5DFC8" />
          <path
            d="M14 5.5 20 14.8l-3.4 6.7h-5.2L8 14.8 14 5.5Z"
            stroke="#5C443C"
            strokeWidth="1.5"
            strokeLinejoin="round"
          />
          <path d="M14 5.5v7.5" stroke="#5C443C" strokeWidth="1.4" strokeLinecap="round" />
          <circle cx="14" cy="14.2" r="1.4" fill="#C96F53" />
        </svg>
      );

    default:
    case 'pouch':
      return (
        <svg viewBox="0 0 28 28" fill="none" className={className} aria-hidden="true">
          <path
            d="M11 8.5h6l3.4 8.2a4.6 4.6 0 0 1-4.3 6.3h-4.2a4.6 4.6 0 0 1-4.3-6.3L11 8.5Z"
            fill="#F4E2CC"
            stroke="#5C443C"
            strokeWidth="1.5"
            strokeLinejoin="round"
          />
          <path
            d="M10.5 8.5 9.2 6h9.6l-1.3 2.5"
            stroke="#5C443C"
            strokeWidth="1.4"
            strokeLinejoin="round"
          />
          <path d="M10.5 10.5h7" stroke="#C8645E" strokeWidth="1.5" strokeLinecap="round" />
        </svg>
      );

    case 'gem':
      return (
        <svg viewBox="0 0 28 28" fill="none" className={className} aria-hidden="true">
          <path d="M8.8 7.5h10.4l3.5 5-8.7 9.5-8.7-9.5 3.5-5Z" fill="#F4DCE3" />
          <path
            d="M8.8 7.5h10.4l3.5 5-8.7 9.5-8.7-9.5 3.5-5Z"
            stroke="#5C443C"
            strokeWidth="1.5"
            strokeLinejoin="round"
          />
          <path
            d="M5.3 12.5h17.4M10.8 12.5 14 22l3.2-9.5M10.8 12.5 12 7.5M17.2 12.5 16 7.5"
            stroke="#C8645E"
            strokeWidth="1.25"
            strokeLinecap="round"
            strokeLinejoin="round"
            strokeOpacity="0.72"
          />
        </svg>
      );
  }
};
