import { create } from 'zustand';

import { onSessionReset } from '../../shared/lib/sessionBus';
import type { CardContentResponse, CardDigestResponse, TechCard } from '../../shared/types/card';

export type LearningState = 'idle' | 'loading' | 'reading' | 'explanation' | 'chatting';

/** 阅读态内的视图：读原文/译文，还是读 AI 生成的中文导读 */
export type ReadingView = 'original' | 'digest';

/** 原文视图里的显示语言：逐段中文译文 或 英文原文（原文是中文 README 时恒为 zh） */
export type ContentLang = 'zh' | 'en';

export interface ChatMessage {
  role: 'user' | 'assistant';
  content: string;
  timestamp: number;
  /** 本地提示消息（请求失败），并非模型输出 */
  error?: boolean;
}

interface LearningStoreState {
  /** 抽屉是否可见 */
  open: boolean;
  /**
   * 五态：reading（先读原文）/ loading（创建会话中）/ explanation（卡片要点）
   * / chatting（问答）/ idle（关闭）
   */
  state: LearningState;
  sessionId: string | null;
  card: TechCard | null;
  /** 原文快照（reading 态展示）；会话创建被延后，所以它早于 sessionId 存在 */
  content: CardContentResponse | null;
  /**
   * 中文导读（reading 态按需展示）。
   *
   * 与 content 分开存：原文与导读是同一张卡片的两个视图，用户可来回切换，
   * 互不覆盖；且导读按需拉取（未命中缓存时后端会真实调用 LLM），所以它有
   * 独立的 pending 与「可用/不可用」状态，不与原文的加载耦合。
   */
  digest: CardDigestResponse | null;
  /** 中文导读是否正在生成/拉取中 */
  digestPending: boolean;
  /** reading 态当前展示的是原文还是中文导读 */
  readView: ReadingView;
  /** 原文视图里显示中文译文还是英文原文（无译文时只能是 en） */
  contentLang: ContentLang;
  /**
   * 会话主题。
   *
   * 从服务端恢复历史会话时未必拿得到卡片（卡片可能已不在知识库里），
   * 所以标题不能只依赖 `card.title`，得有一份独立于卡片的主题。
   */
  topic: string;
  explanation: string;
  messages: ChatMessage[];
  /** 是否正在等待模型回复 */
  pending: boolean;
  /** 输入框内容 */
  question: string;

  setOpen: (open: boolean) => void;
  setState: (state: LearningState) => void;
  setSessionId: (sessionId: string | null) => void;
  setCard: (card: TechCard | null) => void;
  setContent: (content: CardContentResponse | null) => void;
  setDigest: (digest: CardDigestResponse | null) => void;
  setDigestPending: (pending: boolean) => void;
  setReadView: (view: ReadingView) => void;
  setContentLang: (lang: ContentLang) => void;
  setTopic: (topic: string) => void;
  setExplanation: (explanation: string) => void;
  setMessages: (messages: ChatMessage[]) => void;
  appendMessage: (message: ChatMessage) => void;
  setPending: (pending: boolean) => void;
  setQuestion: (question: string) => void;
  reset: () => void;
}

const INITIAL_STATE = {
  open: false,
  state: 'idle' as LearningState,
  sessionId: null,
  card: null,
  content: null,
  digest: null,
  digestPending: false,
  readView: 'original' as ReadingView,
  contentLang: 'zh' as ContentLang,
  topic: '',
  explanation: '',
  messages: [] as ChatMessage[],
  pending: false,
  question: '',
};

/** 学习会话抽屉状态 */
export const useLearningStore = create<LearningStoreState>((set) => ({
  ...INITIAL_STATE,

  setOpen: (open) => set({ open }),
  setState: (state) => set({ state }),
  setSessionId: (sessionId) => set({ sessionId }),
  setCard: (card) => set({ card }),
  setContent: (content) => set({ content }),
  setDigest: (digest) => set({ digest }),
  setDigestPending: (digestPending) => set({ digestPending }),
  setReadView: (readView) => set({ readView }),
  setContentLang: (contentLang) => set({ contentLang }),
  setTopic: (topic) => set({ topic }),
  setExplanation: (explanation) => set({ explanation }),
  setMessages: (messages) => set({ messages }),
  appendMessage: (message) => set((prev) => ({ messages: [...prev.messages, message] })),
  setPending: (pending) => set({ pending }),
  setQuestion: (question) => set({ question }),
  reset: () => set(INITIAL_STATE),
}));

/**
 * 订阅「会话已重置」（登出 / 换账号）：丢弃上一个账号的学习会话。
 *
 * 【为什么在 store 模块里订阅】
 * auth 视图需要清掉的是本地抽屉状态（开着的话题、对话消息），而 auth 不得 import
 * learning。这里在模块加载期挂到 shared 总线上，由 learning 自己清理自己。
 * 该模块被 useLearningSession 引入，随路由一起加载，订阅在整个生命周期内有效。
 */
onSessionReset(() => {
  useLearningStore.getState().reset();
});
