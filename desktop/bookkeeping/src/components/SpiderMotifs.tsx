import React from 'react';

/**
 * Ultra-delicate corner spider-web filigree reminiscent of fine banknote engraving.
 * Rendered at low opacity as an understated Spider-Man companion motif.
 */
export const CornerWebFiligree: React.FC<{
  className?: string;
  variant?: 'peter' | 'lan';
}> = ({ className = '', variant = 'peter' }) => {
  const strokeOpacity = variant === 'peter' ? 0.16 : 0.08;
  return (
    <svg
      viewBox="0 0 180 180"
      fill="none"
      aria-hidden="true"
      className={`pointer-events-none select-none ${className}`}
    >
      {/* Radial silk threads from top-right corner */}
      <g stroke="currentColor" strokeWidth="0.75" strokeOpacity={strokeOpacity}>
        <line x1="180" y1="0" x2="26" y2="12" />
        <line x1="180" y1="0" x2="48" y2="54" />
        <line x1="180" y1="0" x2="78" y2="102" />
        <line x1="180" y1="0" x2="122" y2="144" />
        <line x1="180" y1="0" x2="168" y2="164" />

        {/* Concentric scalloped silk arcs */}
        <path d="M138 3 Q146 24 140 34 Q154 44 152 54 Q166 56 177 52" />
        <path d="M100 6 Q114 34 106 54 Q126 68 122 88 Q144 96 154 114 Q168 112 178 106" />
        <path d="M62 9 Q84 44 74 74 Q102 92 96 122 Q124 134 138 156" />
      </g>
    </svg>
  );
};

/**
 * Minimalist geometric spider insignia for Peter's wallet face and subtle touches.
 */
export const MinimalSpiderMark: React.FC<{ className?: string }> = ({
  className = 'w-3.5 h-3.5',
}) => (
  <svg
    viewBox="0 0 24 24"
    fill="none"
    stroke="currentColor"
    strokeWidth="1.6"
    strokeLinecap="round"
    strokeLinejoin="round"
    aria-hidden="true"
    className={className}
  >
    {/* Body */}
    <ellipse cx="12" cy="9.2" rx="1.8" ry="2" fill="currentColor" stroke="none" />
    <ellipse cx="12" cy="14.5" rx="2.6" ry="3.3" fill="currentColor" stroke="none" />
    {/* Upper legs */}
    <path d="M10.2 9.5 L6.5 6.5 L5 3.5" />
    <path d="M13.8 9.5 L17.5 6.5 L19 3.5" />
    {/* Mid-upper legs */}
    <path d="M9.8 11.2 L5.2 9.8 L3.5 11.5" />
    <path d="M14.2 11.2 L18.8 9.8 L20.5 11.5" />
    {/* Mid-lower legs */}
    <path d="M9.7 13.5 L5.2 14.8 L4 17.8" />
    <path d="M14.3 13.5 L18.8 14.8 L20 17.8" />
    {/* Rear legs */}
    <path d="M10.4 16 L7.5 18.8 L7 21.5" />
    <path d="M13.6 16 L16.5 18.8 L17 21.5" />
  </svg>
);

/**
 * Delicate hanging silk thread + tiny heart-web node for romantic section accents.
 */
export const SilkHeartMark: React.FC<{ className?: string }> = ({
  className = 'w-3.5 h-3.5',
}) => (
  <svg
    viewBox="0 0 20 20"
    fill="none"
    stroke="currentColor"
    strokeWidth="1.4"
    strokeLinecap="round"
    strokeLinejoin="round"
    aria-hidden="true"
    className={className}
  >
    <line x1="10" y1="1.5" x2="10" y2="6.2" strokeOpacity="0.6" />
    <path d="M10 15.8 C10 15.8 4.8 12.6 4.8 9.2 C4.8 7.6 6 6.5 7.4 6.5 C8.5 6.5 9.4 7.1 10 8 C10.6 7.1 11.5 6.5 12.6 6.5 C14 6.5 15.2 7.6 15.2 9.2 C15.2 12.6 10 15.8 10 15.8 Z" />
  </svg>
);
