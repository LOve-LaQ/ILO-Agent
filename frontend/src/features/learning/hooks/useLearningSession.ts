import { useQueryClient } from '@tanstack/react-query';
import { useCallback, useRef } from 'react';

import { useToastStore } from '../../../components/ui/toastStore';
import { useAccessToken } from '../../../shared/api/authToken';
import { fetchCard, fetchCardContent, fetchCardDigest } from '../../../shared/api/cardContent';
import { ApiError } from '../../../shared/api/client';
import {
  fetchSessionDetail,
  fetchSessions,
  meKeys,
  type SessionMessage,
} from '../../../shared/api/me';
import type { TechCard } from '../../../shared/types/card';
import { createLearningSession, sendLearningMessage, type ChatTurn } from '../api';
import { buildExplanation } from '../explanation';
import { useLearningStore, type ChatMessage } from '../store';

/**
 * 学习会话编排
 *
 * 从原 index.html 的 startLearning / startChatting / sendMessage / persistSession /
 * restoreSession 迁移而来。与原实现的两处关键差异：
 * - 删除前端硬编码的 fallbackAnswer（假回答），失败时推入显式的错误提示消息
 * - **不再用 localStorage 假装持久化**：对话与进度本来就已经由后端写进
 *   `chat_messages` / `learning_sessions`（`/learning/chat` 每轮都落库），
 *   刷新后从「我的 → 学习记录」回看即可；`restore()` 也改为读服务端而不是读浏览器，
 *   这样换设备、换浏览器都还在，也不再受浏览器清理数据的影响。
 * - **先读后问**：`startLearning` 只打开原文阅读态，会话延后到用户点「直接提问」
 *   才创建 —— 只读不提问不会在学习记录里留下一批零对话的空会话。
 */

/** 服务端一条对话 → 前端气泡；时间戳取 created_at，保证回看顺序与落库一致 */
function toChatMessage(message: SessionMessage): ChatMessage {
  const at = new Date(message.created_at).getTime();
  return {
    role: message.role,
    content: message.content,
    timestamp: Number.isNaN(at) ? Date.now() : at,
  };
}

export function useLearningSession() {
  const open = useLearningStore((s) => s.open);
  const state = useLearningStore((s) => s.state);
  const sessionId = useLearningStore((s) => s.sessionId);
  const card = useLearningStore((s) => s.card);
  const content = useLearningStore((s) => s.content);
  const digest = useLearningStore((s) => s.digest);
  const digestPending = useLearningStore((s) => s.digestPending);
  const readView = useLearningStore((s) => s.readView);
  const setReadView = useLearningStore((s) => s.setReadView);
  const contentLang = useLearningStore((s) => s.contentLang);
  const setContentLang = useLearningStore((s) => s.setContentLang);
  const topic = useLearningStore((s) => s.topic);
  const explanation = useLearningStore((s) => s.explanation);
  const messages = useLearningStore((s) => s.messages);
  const pending = useLearningStore((s) => s.pending);
  const question = useLearningStore((s) => s.question);
  const setQuestion = useLearningStore((s) => s.setQuestion);
  const showToast = useToastStore((s) => s.show);

  const queryClient = useQueryClient();
  const token = useAccessToken();
  /** 同一个登录态只尝试恢复一次，避免每次重渲染都去开抽屉 */
  const restoredFor = useRef<string | null>(null);

  /**
   * 打开抽屉并进入**原文阅读态**。
   *
   * 这里**不创建会话**：先让用户读原文，会话在「直接提问」时才真正建立，
   * 这样「一次学习」的记录里都有实际对话，不会掺进零对话的空会话。
   */
  const startLearning = useCallback(async (item: TechCard) => {
    const store = useLearningStore.getState();
    store.setCard(item);
    store.setTopic(item.title);
    store.setOpen(true);
    store.setState('reading');
    store.setSessionId(null);
    store.setContent(null);
    store.setDigest(null);
    store.setDigestPending(false);
    store.setReadView('original');
    // 默认中文：后端有逐段译文（content_zh）就优先中文，没有则退回英文原文
    store.setContentLang('zh');
    store.setExplanation('');
    store.setMessages([]);
    store.setPending(false);
    store.setQuestion('');

    try {
      const content = await fetchCardContent(item.id);
      // 请求回来时用户可能已关掉抽屉或去读别的卡片了，别覆盖人家正在看的内容
      if (useLearningStore.getState().card?.id !== item.id) return;
      useLearningStore.getState().setContent(content);
      // 有译文才默认中文；没有译文（或译文已过期）时不能停在空白的中文视图
      useLearningStore.getState().setContentLang(content.content_zh ? 'zh' : 'en');
    } catch (error) {
      // 原文拿不到不阻断流程：阅读页会降级展示卡片简介，「直接提问」依然可用
      console.warn('读取原文失败:', error);
    }
  }, []);

  /**
   * 按卡片 id 打开学习页（路由 `/cards/:cardId` 的数据装载入口）。
   *
   * 从列表点进来时会带上卡片对象（避免多一次请求）；刷新页面或直接打开
   * 分享链接时没有上下文，回查 `/discover/cards/{id}`。已经在看同一张卡时
   * 不重复重置，避免路由重渲染把正在读的内容/会话冲掉。
   */
  const openCardById = useCallback(
    async (cardId: string, provided?: TechCard | null) => {
      const current = useLearningStore.getState();
      if (current.open && current.card?.id === cardId) return;

      let item = provided && provided.id === cardId ? provided : null;
      if (!item) {
        try {
          item = await fetchCard(cardId);
        } catch (error) {
          console.warn('读取卡片失败:', error);
          showToast('卡片不存在或暂时无法加载');
          const store = useLearningStore.getState();
          if (store.card?.id === cardId) {
            store.setOpen(false);
            store.setState('idle');
          }
          return;
        }
      }
      // 回查期间用户可能已经关掉或切到别的卡片了
      const latest = useLearningStore.getState();
      if (latest.open && latest.card?.id === cardId) return;
      await startLearning(item);
    },
    [startLearning, showToast],
  );

  /**
   * 从原文页进入问答态 —— 会话在此刻才创建（「一次学习」= 真的开始问了）。
   *
   * 会话已存在时直接切态（例如用户看完「卡片要点」又回来点提问）。
   */
  const startChatting = useCallback(async () => {
    const store = useLearningStore.getState();
    if (store.sessionId) {
      store.setState('chatting');
      return;
    }

    const card = store.card;
    if (!card) return;

    store.setState('loading');
    try {
      const data = await createLearningSession(card);
      store.setSessionId(data.session_id);
      store.setState('chatting');
    } catch (error) {
      // 未登录：后端 /learning/* 一律 401，此刻客户端已把用户引导去登录页。
      // 这种情况绝不能退回「本地卡片要点讲解」——那等于假装成功，误导用户。
      if (error instanceof ApiError && error.status === 401) {
        store.setOpen(false);
        store.setState('idle');
        store.setSessionId(null);
        showToast('请先登录再开始学习');
        return;
      }
      // 其他失败退回卡片要点：至少不把用户丢在一个一直转圈的空白页上
      console.warn('创建学习会话失败，已回退为本地卡片要点讲解', error);
      showToast('⚠️ 会话创建失败，已使用本地卡片要点讲解');
      store.setExplanation(buildExplanation(card));
      store.setState('explanation');
    }
  }, [showToast]);

  /**
   * 切到「中文导读」视图，并确保拿到内容。
   *
   * 未命中缓存时后端会真实调用一次 LLM（故它要求登录、单独限流），据此：
   * - 已经拿过就直接切视图，不重复付费；
   * - 401 说明未登录 → 提示并留在原文视图，不把用户丢进一个空白导读页；
   * - 其它失败也退回原文视图（这兜的是网络/网关级异常；后端自身的「生成不了」
   *   是正常响应 origin='unavailable'，不抛错，交给视图层按 reason 展示）。
   */
  const loadDigest = useCallback(async () => {
    const store = useLearningStore.getState();
    const card = store.card;
    if (!card) return;
    if (store.digest) {
      store.setReadView('digest');
      return;
    }

    store.setReadView('digest');
    store.setDigestPending(true);
    try {
      const data = await fetchCardDigest(card.id);
      // 请求回来时用户可能已切到别的卡片，别把结果写到别人头上
      if (useLearningStore.getState().card?.id !== card.id) return;
      useLearningStore.getState().setDigest(data);
    } catch (error) {
      if (useLearningStore.getState().card?.id !== card.id) return;
      console.warn('读取中文导读失败:', error);
      store.setReadView('original');
      if (error instanceof ApiError && error.status === 401) {
        showToast('请先登录再查看中文导读');
      } else {
        showToast('中文导读暂时不可用，请稍后重试');
      }
    } finally {
      useLearningStore.getState().setDigestPending(false);
    }
  }, [showToast]);

  /** 原文页 → 卡片要点（本地模板，零成本；提问阶段才走 DeepSeek） */
  const showCardPoints = useCallback(() => {
    const store = useLearningStore.getState();
    const card = store.card;
    if (!card) return;
    store.setExplanation(buildExplanation(card));
    store.setState('explanation');
  }, []);

  /**
   * 回到「先读原文」态 —— 让 原文 ⇄ 卡片要点 ⇄ 问答 三步成为闭环。
   *
   * 【为什么需要】此前这个状态机是**单向**的：reading → explanation → chatting
   * 之后没有任何回退路径，用户看完「卡片要点」就再也回不到 README，
   * 在问答里想对照原文只能关掉抽屉重来（关掉还会丢掉当前会话上下文）。
   *
   * 【为什么只切 state】刻意**不动** sessionId / messages / content / digest / readView：
   * - 会话与对话是用户已经付出的成本，回退一个视图不该把它们清掉 ——
   *   清掉的话「回看原文再回来接着问」就变成「重开一次会话」，等于惩罚用户点了返回；
   * - readView 也保留：上次在中文导读页，回来就该还在导读页。
   * 这也是它与 `startLearning` 的区别：那个是「开始一次新学习」，会重置全部状态。
   */
  const backToReading = useCallback(() => {
    useLearningStore.getState().setState('reading');
  }, []);

  const send = useCallback(async () => {
    const store = useLearningStore.getState();
    const q = store.question.trim();
    if (!q || store.pending) return;

    store.setQuestion('');
    store.setPending(true);
    store.appendMessage({ role: 'user', content: q, timestamp: Date.now() });

    try {
      if (!store.sessionId) {
        throw new Error('学习会话未建立');
      }
      const history: ChatTurn[] = useLearningStore
        .getState()
        .messages.map((message) => ({ role: message.role, content: message.content }));
      const data = await sendLearningMessage(store.sessionId, q, history);
      store.appendMessage({ role: 'assistant', content: data.response, timestamp: Date.now() });
      // 这轮对话已落库，让「学习记录」立刻能看到新内容
      void queryClient.invalidateQueries({ queryKey: meKeys.all });
    } catch (error) {
      console.warn('AI 回答失败:', error);
      store.appendMessage({
        role: 'assistant',
        content: '⚠️ 回答失败：暂时无法连接讲解服务，请稍后重试。',
        timestamp: Date.now(),
        error: true,
      });
    } finally {
      store.setPending(false);
    }
  }, [queryClient]);

  /** 关闭抽屉（保留会话数据，与原行为一致） */
  const close = useCallback(() => {
    const store = useLearningStore.getState();
    store.setOpen(false);
    store.setState('idle');
  }, []);

  /**
   * 恢复上一次未完成的学习会话（刷新页面 / 换设备后都能续上）。
   *
   * 只恢复**未完成**的最近一次会话：已完成的会话属于「回看」，那是「我的 → 学习记录」
   * 的职责，没必要每次打开页面都把抽屉弹出来。
   *
   * 讲解文本不在恢复范围内 —— 它是本地模板产物（`buildExplanation`），后端只存对话与
   * 进度，所以从服务端续上时直接进问答态，不伪造一段讲解气泡。
   */
  const restore = useCallback(async () => {
    if (!token || restoredFor.current === token) return;
    restoredFor.current = token;

    const store = useLearningStore.getState();
    if (store.open) return;

    try {
      // 恢复探测是一次性的「取最近一条」，绝不能写进 meKeys.sessions()（='all'）
      // 缓存：那是「我的 → 学习记录」列表（limit=50）的 key，若用 limit=1 的结果
      // 填充，用户紧接着进学习记录会命中这份残缺缓存，只显示 1 条还和角标总数打架。
      // 直接调 API、不经过 queryClient，就不污染任何列表缓存。
      const list = await fetchSessions({ limit: 1 });
      const latest = list.items[0];
      if (!latest || latest.state === 'completed') return;

      const detail = await queryClient.fetchQuery({
        queryKey: meKeys.session(latest.session_id),
        queryFn: () => fetchSessionDetail(latest.session_id),
      });
      if (detail.messages.length === 0) return;

      // 请求回来时用户可能已经自己打开了别的会话，别把人家正在看的覆盖掉
      if (useLearningStore.getState().open) return;

      store.setSessionId(latest.session_id);
      store.setTopic(latest.topic);
      store.setCard(null);
      store.setExplanation('');
      store.setMessages(detail.messages.map(toChatMessage));
      store.setState('chatting');
      store.setOpen(true);
    } catch {
      /* 恢复只是锦上添花：失败就安静地不恢复，不打断用户 */
    }
  }, [token, queryClient]);

  return {
    open,
    state,
    sessionId,
    card,
    content,
    digest,
    digestPending,
    readView,
    setReadView,
    contentLang,
    setContentLang,
    topic,
    explanation,
    messages,
    pending,
    question,
    setQuestion,
    startLearning,
    openCardById,
    startChatting,
    loadDigest,
    showCardPoints,
    backToReading,
    send,
    close,
    restore,
  };
}
