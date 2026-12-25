import {BottomSheet,sheetPanelClass} from './BottomSheet';
import React, { useRef } from 'react';
import { Check, Upload, X } from 'lucide-react';
import { CARD_BACKGROUND_PRESETS } from '../ledger/ledger';
import { CardBackgroundPreset, WalletProfile } from '../types/ledger';

interface BackgroundPickerSheetProps {
  wallet: WalletProfile | null;
  onClose: () => void;
  onSelectBackground: (bg: CardBackgroundPreset) => Promise<boolean>;
}

export const BackgroundPickerSheet: React.FC<BackgroundPickerSheetProps> = ({
  wallet,
  onClose,
  onSelectBackground,
}) => {
  const fileInputRef = useRef<HTMLInputElement | null>(null);

  if (!wallet) return null;

  const handleFileChange = (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (!file) return;
    if(!/^image\/(png|jpeg|webp)$/.test(file.type)||file.size>1_400_000){alert("请选择 1.4MB 以内的 JPG、PNG 或 WebP");return;}
    const reader = new FileReader();
    reader.onload = async () => {
      if (typeof reader.result === 'string') {
        if(await onSelectBackground({
          id: `custom-${Date.now()}`,
          name: '相册自选',
          subtitle: file.name,
          kind: 'custom',
          imageUrl: reader.result,
          gradientClass: 'from-[#364452] to-[#232B34]',
        }))onClose();
      }
    };
    reader.readAsDataURL(file);
    e.target.value = '';
  };

  return (
    <BottomSheet label={`更换 ${wallet.displayName} 卡面背景`} onClose={onClose}>

      <div className={sheetPanelClass}>
        <div className="w-9 h-1 rounded-full bg-ledger-border mx-auto mb-3.5" />

        <div className="flex items-center justify-between mb-4">
          <div>
            <h3 className="text-[15px] font-semibold text-ledger-ink">
              更换「{wallet.roleLabel}」卡面背景
            </h3>
            <p className="text-[11.5px] text-ledger-ink-muted mt-0.5">
              仅修改 {wallet.displayName} 这一面，另一面会保持原样
            </p>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="关闭"
            className="w-9 h-9 -mr-1.5 flex items-center justify-center rounded-full text-ledger-ink-muted hover:bg-ledger-surface-muted transition-colors"
          >
            <X className="w-4.5 h-4.5 stroke-[1.8]" />
          </button>
        </div>

        {/* Upload Local Image */}
        <input
          ref={fileInputRef}
          type="file"
          accept="image/png,image/jpeg,image/webp"
          onChange={handleFileChange}
          className="hidden"
        />
        <button
          type="button"
          onClick={() => fileInputRef.current?.click()}
          className="w-full h-11 rounded-[14px] bg-ledger-surface-muted hover:bg-[#EDE5D9] active:scale-[0.99] transition-all flex items-center justify-center gap-2 text-[13px] font-medium text-ledger-ink border border-[#E7DDD0]"
        >
          <Upload className="w-4 h-4 stroke-[1.75] text-ledger-ink-secondary" />
          <span>从相册选一张照片</span>
        </button>

        {/* Curated Presets Grid */}
        <div className="mt-4">
          <div className="text-[11.5px] text-ledger-ink-muted mb-2.5">推荐卡面</div>
          <div className="grid grid-cols-3 gap-2.5">
            {CARD_BACKGROUND_PRESETS.map((preset) => {
              const isSelected = wallet.background.id === preset.id;
              return (
                <button
                  key={preset.id}
                  type="button"
                  onClick={async()=>{if(await onSelectBackground(preset))onClose()}}
                  className="group text-left focus-visible:outline-none"
                >
                  <div
                    className={`relative aspect-[16/10] rounded-[13px] overflow-hidden bg-gradient-to-br ${
                      preset.gradientClass ?? 'from-[#443B34] to-[#2B241F]'
                    } transition-all ${
                      isSelected
                        ? 'ring-2 ring-ledger-ink ring-offset-2 ring-offset-ledger-surface-strong'
                        : 'ring-1 ring-ledger-ink/10 group-hover:ring-ledger-ink/30'
                    }`}
                  >
                    {preset.kind === 'image' && preset.imageUrl && (
                      <img
                        src={preset.imageUrl}
                        alt={preset.name}
                        referrerPolicy="no-referrer"
                        className="w-full h-full object-cover"
                      />
                    )}
                    <div className="absolute inset-0 bg-gradient-to-t from-black/32 via-transparent to-transparent" />
                    {isSelected && (
                      <span className="absolute top-1.5 right-1.5 w-5 h-5 rounded-full bg-ledger-surface-strong text-ledger-ink flex items-center justify-center shadow-sm">
                        <Check className="w-3 h-3 stroke-[2.5]" />
                      </span>
                    )}
                  </div>
                  <div className="mt-1.5 text-[11.5px] font-medium text-ledger-ink truncate">
                    {preset.name}
                  </div>
                  <div className="text-[10px] text-ledger-ink-muted truncate">
                    {preset.subtitle}
                  </div>
                </button>
              );
            })}
          </div>
        </div>
      </div>
    </BottomSheet>
  );
};
