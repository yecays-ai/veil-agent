export type ThemeId = "parchment" | "rose" | "mist" | "midnight";

export type NavId =
  | "home"
  | "chat"
  | "favorites"
  | "journal"
  | "activity"
  | "footprints"
  | "memory-vault"
  | "recall"
  | "profile"
  | "my-profile"
  | "ledger"
  | "mcp"
  | "diagnostics"
  | "settings";

export type ReasoningEffort = "" | "none" | "minimal" | "low" | "medium" | "high" | "xhigh" | "max";

export interface VeilModel {
  id: string;
  shortName: string;
  subscription?: boolean;
  variant: string;
  provider: string;
  providerId?: string;
  iconKey: "gemini" | "claude" | "gpt" | "grok";
}

export type ReasoningStep = { id: string; type: "thought" | "tool"; text: string };

export interface TransferPayload {
  amount: number;
  note: string;
  direction: "to-peter" | "from-peter";
  status: "pending" | "received" | "returned" | "declined";
  receipt?: boolean;
}

export interface GiftPayload {
  emoji: string;
  name: string;
  note: string;
  direction: "to-peter" | "from-peter";
  status: "pending" | "accepted" | "declined" | "returned" | "unknown";
}

export interface MusicPayload {
  title: string;
  artist: string;
  url?: string;
}

export interface WhisperPayload {
  hint: string;
  secret: string;
  revealed: boolean;
}

export interface DecisionPayload {
  question: string;
  result: string;
  options: string[];
}

export interface StickerPayload {
  id: string;
  label: string;
  file?: string;
  sendText?: string;
  caption?: string;
}

export type StickerPack = { id: string; name: string; stickers: StickerPayload[] };
export type StickerCatalog = { packs: StickerPack[]; history: Record<string, string> };
export type ChatUploads = { files: File[]; accepted: (file: File) => void };

export interface ChatMedia {
  id: string;
  kind: string;
  mime?: string;
  filename?: string;
  name?: string;
  duration?: number;
  transcript?: string;
  localUrl?: string;
  album?: ChatMedia[];
  transcription_pending?: boolean;
  transcription_error?: string;
  delivery_error?: string;
}
export interface ChatAttachment {
  id: string;
  filename: string;
  mime: string;
  view: string;
  name: string;
  size: number;
  kind?: string;
}

export interface ChatMessage {
  id: string;
  timelineId?: number;
  attachments?: ChatAttachment[];
  sender: "peter" | "user" | "system";
  kind?: "text" | "transfer" | "gift" | "sticker" | "system" | "interaction" | "music" | "whisper" | "decision";
  content: string;
  timestamp: string;
  dateKey?: string; // e.g. '2026-12-24'
  receipt?: "processing" | "read";
  pendingVoice?: boolean;
  voiceState?: { play_state: 'unplayed' | 'partial' | 'complete'; play_count: number; transcript_viewed: boolean };
  pending?: boolean;
  requestId?: string;
  inputMessageIds?: string[];
  autonomous?: boolean;
  approvalId?: number;
  life?: LifeTarget & { undo?: string };
  deliveryRejected?: string;
  recalled?: boolean;
  bookmarkedByUser?: boolean;
  bookmarkedByPeter?: boolean;
  peterBookmarkNote?: string;
  reactions?: string[];
  userReaction?: string;
  sentAt?: string;
  hasHeart?: boolean;
  optionalInteraction?: boolean;
  interactionTarget?: string;
  pat?: { actor: "user" | "character"; body: string; history: boolean };
  quote?: {
    id?: string;
    sender?: "peter" | "user";
    preview: string;
  };
  reasoningSteps?: ReasoningStep[];
  reasoningDurationSec?: number;
  media?: ChatMedia;
  transfer?: TransferPayload;
  gift?: GiftPayload;
  sticker?: StickerPayload;
  music?: MusicPayload;
  whisper?: WhisperPayload;
  decision?: DecisionPayload;
}

type RelationshipSide = {
  blocked: boolean;
  remark: string;
  signature: string;
  pat_text: string;
};
export type Relationship = {
  user: RelationshipSide;
  character: RelationshipSide;
};

export type LifeTarget = { id: string; day?: string };
