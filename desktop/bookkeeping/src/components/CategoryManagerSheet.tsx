import {BottomSheet} from './BottomSheet';
import React, { useEffect, useState } from 'react';
import { Check, Pencil, Plus, Trash2, X } from 'lucide-react';
import { CATEGORY_COLOR_SWATCHES } from '../ledger/ledger';
import { CategoryIconId, CategoryMeta } from '../types/ledger';
import { CATEGORY_ICON_OPTIONS, WarmCategoryIcon } from './HandDrawnIcons';

interface CategoryManagerSheetProps {
  isOpen: boolean;
  initialType?: 'expense' | 'income';
  categories: CategoryMeta[];
  onClose: () => void;
  onAddCategory: (cat: CategoryMeta) => Promise<boolean>;
  onUpdateCategory: (cat: CategoryMeta) => Promise<boolean>;
  onDeleteCategory: (catId: string) => Promise<boolean>;
}

export const CategoryManagerSheet: React.FC<CategoryManagerSheetProps> = ({
  isOpen,
  initialType = 'expense',
  categories,
  onClose,
  onAddCategory,
  onUpdateCategory,
  onDeleteCategory,
}) => {
  const [activeType, setActiveType] = useState<'expense' | 'income'>(initialType);
  const [editingId, setEditingId] = useState<string | 'new' | null>(null);
  const [draftName, setDraftName] = useState('');
  const [draftIcon, setDraftIcon] = useState<CategoryIconId>('coffee');
  const [draftSwatchIdx, setDraftSwatchIdx] = useState<number>(0);

  useEffect(() => {
    if (isOpen) {
      setActiveType(initialType);
      setEditingId(null);
    }
  }, [isOpen, initialType]);

  if (!isOpen) return null;

  const list = categories.filter((c) => c.type === activeType);

  const openCreateForm = () => {
    setEditingId('new');
    setDraftName('');
    setDraftIcon(activeType === 'expense' ? 'coffee' : 'pouch');
    setDraftSwatchIdx(activeType === 'expense' ? 2 : 0);
  };

  const openEditForm = (cat: CategoryMeta) => {
    setEditingId(cat.id);
    setDraftName(cat.label);
    setDraftIcon(cat.iconId);
    const foundIdx = CATEGORY_COLOR_SWATCHES.findIndex((s) => s.color === cat.barColor);
    setDraftSwatchIdx(foundIdx >= 0 ? foundIdx : 0);
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    const trimmed = draftName.trim();
    if (!trimmed) return;
    const swatch = CATEGORY_COLOR_SWATCHES[draftSwatchIdx] ?? CATEGORY_COLOR_SWATCHES[0];

    if(!editingId)return;
    const save=editingId==='new'?onAddCategory:onUpdateCategory;
    if(await save({id:editingId==='new'?crypto.randomUUID():editingId,label:trimmed,type:activeType,iconId:draftIcon,barColor:swatch.color,tintBg:swatch.tintBg}))setEditingId(null);

  };

  return (
    <BottomSheet label="分类管理" onClose={onClose}>

      <div className="relative z-10 w-full max-w-[460px] max-h-[86%] flex flex-col bg-[#FFFDF9] rounded-t-[28px] px-5 pt-2.5 pb-[max(1.5rem,env(safe-area-inset-bottom))] shadow-2xl border-t border-[#EAE1D5] animate-sheet-up">
        <div className="w-9 h-1 rounded-full bg-[#DFD7CB] mx-auto mb-3 shrink-0" />

        {/* Header */}
        <div className="flex items-center justify-between mb-3.5 shrink-0">
          <h3 className="text-[15.5px] font-semibold text-[#332B25]">
            {editingId === 'new'
              ? `新增${activeType === 'expense' ? '支出' : '收入'}分类`
              : editingId
              ? '编辑分类'
              : '分类管理'}
          </h3>
          <button
            type="button"
            onClick={editingId ? () => setEditingId(null) : onClose}
            aria-label="关闭"
            className="w-9 h-9 -mr-1.5 flex items-center justify-center rounded-full text-[#8C8279] hover:bg-[#F3EEE6] transition-colors"
          >
            <X className="w-4.5 h-4.5 stroke-[1.8]" />
          </button>
        </div>

        {/* Mode 1: Create / Edit Category Form */}
        {editingId ? (
          <form onSubmit={handleSubmit} className="overflow-y-auto no-scrollbar space-y-4 pb-1">
            {/* Live Preview + Name Input */}
            <div className="flex items-center gap-3">
              <div
                className={`w-12 h-12 rounded-[15px] ${
                  CATEGORY_COLOR_SWATCHES[draftSwatchIdx]?.tintBg ?? 'bg-[#F5EFE6]'
                } flex items-center justify-center shrink-0 ring-1 ring-[#332B25]/[0.06]`}
              >
                <WarmCategoryIcon iconId={draftIcon} className="w-7 h-7" />
              </div>

              <input
                type="text"
                maxLength={8}
                value={draftName}
                onChange={(e) => setDraftName(e.target.value)}
                autoFocus
                placeholder="输入分类名，如：奶茶、制品"
                className="flex-1 h-11 px-3.5 rounded-[13px] bg-[#F5EFE6] border border-[#E7DDD0] text-[14px] text-[#332B25] placeholder:text-[#ABA096] focus:outline-none focus:ring-2 focus:ring-[#C8645E]/25"
              />
            </div>

            {/* 12 Hand-Drawn Icon Picker */}
            <div>
              <div className="text-[11.5px] text-[#968B81] mb-2">选择图标</div>
              <div className="grid grid-cols-6 gap-2">
                {CATEGORY_ICON_OPTIONS.map((opt) => {
                  const isPicked = draftIcon === opt.id;
                  return (
                    <button
                      key={opt.id}
                      type="button"
                      onClick={() => setDraftIcon(opt.id)}
                      aria-label={opt.name}
                      className={`h-11 rounded-[12px] flex items-center justify-center transition-all ${
                        isPicked
                          ? 'bg-[#F3EAE0] ring-1.5 ring-[#3A312B]'
                          : 'bg-[#FAF6F0] hover:bg-[#F3ECE2]'
                      }`}
                    >
                      <WarmCategoryIcon iconId={opt.id} className="w-[22px] h-[22px]" />
                    </button>
                  );
                })}
              </div>
            </div>

            {/* 6 Warm Color Swatches */}
            <div>
              <div className="text-[11.5px] text-[#968B81] mb-2">选择配色</div>
              <div className="flex items-center gap-2.5">
                {CATEGORY_COLOR_SWATCHES.map((sw, idx) => {
                  const isPicked = draftSwatchIdx === idx;
                  return (
                    <button
                      key={sw.color}
                      type="button"
                      onClick={() => setDraftSwatchIdx(idx)}
                      aria-label={sw.name}
                      className={`w-8 h-8 rounded-full flex items-center justify-center transition-transform ${
                        isPicked
                          ? 'scale-110 ring-2 ring-[#3A312B] ring-offset-2 ring-offset-[#FFFDF9]'
                          : 'hover:scale-105'
                      }`}
                      style={{ backgroundColor: sw.color }}
                    >
                      {isPicked && <Check className="w-3.5 h-3.5 text-white stroke-[2.6]" />}
                    </button>
                  );
                })}
              </div>
            </div>

            {/* Actions */}
            <div className="flex items-center gap-2.5 pt-2">
              <button
                type="button"
                onClick={() => setEditingId(null)}
                className="flex-1 h-11 rounded-[14px] bg-[#F3EEE6] text-[#6E645C] text-[13px] font-medium hover:bg-[#EAE1D4] transition-colors"
              >
                取消
              </button>
              <button
                type="submit"
                disabled={!draftName.trim()}
                className="flex-[1.6] h-11 rounded-[14px] bg-[#3A312B] text-[#FFFDF9] text-[13.5px] font-medium hover:bg-[#4D423A] active:scale-[0.99] transition-all disabled:opacity-40"
              >
                保存分类
              </button>
            </div>
          </form>
        ) : (
          /* Mode 2: Category List */
          <>
            {/* Type Switcher */}
            <div className="mb-3.5 flex items-center justify-between gap-2 shrink-0">
              <div className="inline-flex items-center p-0.5 rounded-[10px] bg-[#F3EEE6]">
                {(
                  [
                    { id: 'expense', label: '支出分类' },
                    { id: 'income', label: '收入分类' },
                  ] as const
                ).map((opt) => (
                  <button
                    key={opt.id}
                    type="button"
                    onClick={() => setActiveType(opt.id)}
                    className={`px-3 py-1.5 text-[11.5px] font-medium rounded-[8px] transition-all whitespace-nowrap ${
                      activeType === opt.id
                        ? 'bg-[#FFFDF9] text-[#332B25] shadow-[0_1px_2px_rgba(61,51,42,0.08)]'
                        : 'text-[#8C8279] hover:text-[#332B25]'
                    }`}
                  >
                    {opt.label}
                  </button>
                ))}
              </div>

              <button
                type="button"
                onClick={openCreateForm}
                className="h-8 px-3 rounded-[10px] bg-[#3A312B] text-[#FFFDF9] text-[11.5px] font-medium inline-flex items-center gap-1 hover:bg-[#4D423A] active:scale-95 transition-all whitespace-nowrap"
              >
                <Plus className="w-3.5 h-3.5 stroke-[2.2]" />
                <span>新增分类</span>
              </button>
            </div>

            {/* Existing Categories List */}
            <div className="flex-1 min-h-0 overflow-y-auto no-scrollbar divide-y divide-[#F2ECE2]">
              {list.map((cat) => (
                <div
                  key={cat.id}
                  className="py-2.5 flex items-center justify-between gap-3"
                >
                  <button
                    type="button"
                    onClick={() => openEditForm(cat)}
                    className="flex-1 min-w-0 flex items-center gap-3 text-left py-0.5 rounded-lg hover:opacity-80 transition-opacity"
                  >
                    <div
                      className={`w-9 h-9 rounded-[12px] ${cat.tintBg} flex items-center justify-center shrink-0`}
                    >
                      <WarmCategoryIcon iconId={cat.iconId} className="w-[21px] h-[21px]" />
                    </div>
                    <div className="min-w-0 flex items-center gap-2">
                      <span className="text-[13.5px] font-medium text-[#332B25] truncate">
                        {cat.label}
                      </span>
                      <span
                        className="w-2 h-2 rounded-full shrink-0"
                        style={{ backgroundColor: cat.barColor }}
                      />
                    </div>
                  </button>

                  <div className="flex items-center gap-1 shrink-0">
                    <button
                      type="button"
                      onClick={() => openEditForm(cat)}
                      aria-label={`编辑 ${cat.label}`}
                      className="w-8 h-8 rounded-full flex items-center justify-center text-[#8C8279] hover:bg-[#F3EEE6] hover:text-[#332B25] transition-colors"
                    >
                      <Pencil className="w-3.5 h-3.5 stroke-[1.8]" />
                    </button>

                    <button
                      type="button"
                      disabled={list.length <= 1}
                      onClick={() => onDeleteCategory(cat.id)}
                      aria-label={`删除 ${cat.label}`}
                      className="w-8 h-8 rounded-full flex items-center justify-center text-[#A89E94] hover:bg-[#FAEEEE] hover:text-[#C8645E] disabled:opacity-25 transition-colors"
                    >
                      <Trash2 className="w-3.5 h-3.5 stroke-[1.8]" />
                    </button>
                  </div>
                </div>
              ))}
            </div>
          </>
        )}
      </div>
    </BottomSheet>
  );
};
