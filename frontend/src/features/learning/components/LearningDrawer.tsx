import clsx from 'clsx';
import { useCallback, useEffect, useRef } from 'react';
import { useLocation, useNavigate } from 'react-router-dom';

import { MarkdownBody } from '../../../components/ui/MarkdownBody';
import { useLearningSession } from '../hooks/useLearningSession';
import { ChatBubble, TypingBubble } from './ChatBubble';
import styles from './LearningDrawer.module.css';
import { SimilarList } from './SimilarList';

/**
 * 学习会话抽屉：四态 reading（先读原文）/ loading（建会话）/ explanation（卡片要点）
 * / chatting（问答）。
 * 对应原 index.html 的 .drawer 区块，并新增「原文优先」的阅读态。
 *
 * 阅读态内还有一层视图切换：`original`（英文原文快照）↔ `digest`（AI 中文导读）。
 * 大量仓库 README 只有英文，导读是给中文读者的「不读原文也能判断值不值得看」的兜底。
 */

/**
 * 中文导读生成不了时的原因 → 面向用户的中文提示（后端 reason 见 CardDigestResponse）
 *
 * `no_readme` 故意不放在这里：它的措辞取决于卡片是仓库还是文章（文章没有 README，
 * 说「这个仓库取不到 README」既是错话、也会让人以为是故障），交给 digestReasonText
 * 按类型拼。
 */
/**
 * README 相对链接的 GitHub 基址。
 *
 * 例：source_url=https://github.com/o/r，path=docs/README_CN.md
 * → https://github.com/o/r/blob/HEAD/docs/
 * 这样 README 里的 `[English](README.md)` 会跳到 GitHub 上对应的英文文件，
 * 而不是被浏览器解析成站点根路径（/README_CN.md）吃一个 JSON 404。
 */
function githubReadmeLinkBase(
  sourceUrl: string | undefined,
  docPath: string | undefined,
): string | undefined {
  if (!sourceUrl || !docPath) return undefined;
  try {
    const parsed = new URL(sourceUrl);
    if (parsed.hostname.toLowerCase() !== 'github.com') return undefined;
    const [owner, repo] = parsed.pathname.split('/').filter(Boolean);
    if (!owner || !repo) return undefined;
    const dir = docPath.includes('/') ? docPath.slice(0, docPath.lastIndexOf('/') + 1) : '';
    return `https://github.com/${owner}/${repo}/blob/HEAD/${dir}`;
  } catch {
    return undefined;
  }
}

const DIGEST_REASON_TEXT: Record<string, string> = {
  generation_failed: '中文导读生成失败，请稍后重试。',
  not_found: '找不到这张卡片的采集记录，无法生成中文导读。',
  db_unavailable: '数据服务暂时不可用，请稍后重试。',
  db_error: '读取数据失败，请稍后重试。',
};

export function LearningDrawer() {
  const {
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
    startChatting,
    loadDigest,
    showCardPoints,
    backToReading,
    send,
    close,
    restore,
  } = useLearningSession();
  const chatBoxRef = useRef<HTMLDivElement>(null);
  const location = useLocation();
  const navigate = useNavigate();

  /*
   * 学习页现在是独立路由 `/cards/:cardId`，浏览器/手机的返回键天然会回到
   * 上一条历史（主页推荐页），不再直接退出网页。
   *
   * 关闭按钮与 Esc 必须走同一套历史语义：
   * - 从应用内点进来的（location.key 不为 default）→ 后退一步；
   * - 直接打开/刷新在卡片路由上的（没有可回退的站内历史）→ 回首页替换当前项，
   *   否则 navigate(-1) 会直接退出站点。
   * - 首页上由 restore() 自动恢复的会话没有路由（pathname 不是 /cards/...）→ 仅关抽屉。
   */
  const handleClose = useCallback(() => {
    if (location.pathname.startsWith('/cards/')) {
      if (location.key === 'default' || window.history.length <= 1) {
        navigate('/', { replace: true });
      } else {
        navigate(-1);
      }
      return;
    }
    close();
  }, [close, location.key, location.pathname, navigate]);

  // 刷新或换设备后，从服务端续上最近一次未完成的会话（每次登录态只尝试一次）
  useEffect(() => {
    void restore();
  }, [restore]);

  // Esc 关闭（对应原 body 上的 @keydown.escape.window）
  useEffect(() => {
    if (!open) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        handleClose();
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [open, handleClose]);

  // 新消息或等待回复时自动滚到底部
  useEffect(() => {
    const box = chatBoxRef.current;
    if (box && state === 'chatting') {
      box.scrollTop = box.scrollHeight;
    }
  }, [messages, pending, state]);

  if (!open) return null;

  // 从服务端恢复的会话没有卡片对象，退回用会话主题；两者都没有才用兜底文案
  const title = card?.title || topic || '深度讲解';
  // 原文来源：优先用快照记录的 source_url，其次退回卡片自身的 link
  const sourceUrl = content?.source_url || card?.link || '';
  const canSend = !pending && question.trim().length > 0;

  /*
   * 仓库卡与文章卡的措辞必须分开。
   *
   * 文章（dev.to / arXiv 等）从来不会写入 `raw_content`，所以它的 origin 恒为
   * `unavailable`、导读 reason 恒为 `no_readme`。如果沿用仓库那套文案，用户会看到
   * 「这个仓库暂时取不到 README」「打开仓库」—— 既说错了对象，也把「本来就没有正文」
   * 描述成了「取不到」，等于把设计如此讲成了一次故障。
   *
   * `card.type` 缺失时按 repo 处理，与后端（schemas/card.py 的 model_validator）一致。
   */
  const isRepo = (card?.type ?? 'repo') !== 'article';
  const openText = isRepo ? '打开仓库 ↗' : '打开原文 ↗';
  // 有正文才谈得上「看原文」；只有简介时点回去看到的是同一段话，这个入口是空转的
  const hasOriginalText = Boolean(content?.content);
  /*
   * 逐段中文译文：与 content（英文原文）分开字段返回，只在译文指纹与当前原文一致时才有值。
   * 有译文时默认显示中文、可切回英文原文；没有译文（原本中文 / 未翻译 / 译文已过期）时
   * 只能读原文，不显示语言切换，避免切过去看到一个空视图。
   */
  const hasZhText = Boolean(content?.content_zh);
  const showingZh = hasZhText && contentLang === 'zh';
  const translation = content?.translation;
  const readmeLinkBase = isRepo
    ? githubReadmeLinkBase(sourceUrl, content?.meta?.path ?? undefined)
    : undefined;

  const digestReasonText = (reason?: string | null): string => {
    if (reason === 'no_readme') {
      return isRepo
        ? '这个仓库暂时取不到 README 原文，无法生成中文导读。'
        : '这篇文章没有采集到正文，无法生成中文导读。';
    }
    return DIGEST_REASON_TEXT[reason ?? ''] || '中文导读暂时不可用，请稍后重试。';
  };

  return (
    <>
      {/* 半透明底 */}
      <div className="overlay" style={{ zIndex: 45 }} onClick={handleClose} />
      <aside className={styles.drawer}>
        <div className={styles.drawerHead}>
          <div style={{ minWidth: 0 }}>
            <div className={styles.title}>{title}</div>
            <div className={styles.sub}>
              {state === 'reading' ? (
                readView === 'digest'
                  ? isRepo
                    ? 'AI 中文导读 · 依据 README 生成，仅供参考'
                    : 'AI 中文导读 · 依据采集正文生成，仅供参考'
                  : showingZh
                    ? '中文译文 · 逐段翻译，可切换英文原文'
                    : // 文章卡片没有原文快照，落在这里读的是采集时留下的简介，别写成「原文快照」
                      isRepo
                      ? '原文快照 · 先读一读，有疑问再提问'
                      : '采集简介 · 先读一读，有疑问再提问'
              ) : (
                <>
                  会话 <span>{sessionId || '…'}</span> · DeepSeek 驱动
                </>
              )}
            </div>
          </div>
          <button className={clsx('tiny-btn', styles.close)} type="button" onClick={handleClose}>
            ✕
          </button>
        </div>

        {state === 'loading' && (
          <div className={styles.chatLoading}>
            <div className="spin" />
            <p>正在创建学习会话…</p>
          </div>
        )}

        {state === 'reading' && (
          <div className={styles.reading}>
            {readView === 'digest' ? (
              <div className={styles.sourceBar}>
                <span>AI 中文导读</span>
                {digest?.origin === 'generated' ? <code>本次生成</code> : null}
                {digest?.origin === 'cache' ? <code>已缓存</code> : null}
                {sourceUrl ? (
                  <a href={sourceUrl} target="_blank" rel="noopener noreferrer">
                    {openText}
                  </a>
                ) : null}
              </div>
            ) : content ? (
              <div className={styles.sourceBar}>
                {content.origin === 'unavailable' ? (
                  /*
                   * 仓库这里是「本该有 README 但没抓到」，属于降级，需要告警样式；
                   * 文章则是本来就只有简介（正文不入库），这是常态，不该报警。
                   */
                  isRepo ? (
                    <span className={styles.sourceWarn}>
                      该仓库暂无 README（可能已删除或未提供），以下为采集时的项目简介
                    </span>
                  ) : (
                    <span className={styles.sourceWarn}>采集时的原始简介</span>
                  )
                ) : (
                  <>
                    <span>{showingZh ? '中文译文 · 逐段翻译' : '原文快照'}</span>
                    {content.meta?.path ? <code>{content.meta.path}</code> : null}
                    {content.meta?.lang === 'zh' ? <code>中文</code> : null}
                    {content.meta?.sha ? <code>{content.meta.sha.slice(0, 7)}</code> : null}
                    {content.meta?.fetched_at ? (
                      <span>{content.meta.fetched_at.slice(0, 10)}</span>
                    ) : null}
                    {hasZhText ? (
                      <span className={styles.langSwitch} role="group" aria-label="显示语言">
                        <button
                          type="button"
                          className={showingZh ? styles.langBtnActive : styles.langBtn}
                          aria-pressed={showingZh}
                          onClick={() => setContentLang('zh')}
                        >
                          中文
                        </button>
                        <button
                          type="button"
                          className={showingZh ? styles.langBtn : styles.langBtnActive}
                          aria-pressed={!showingZh}
                          onClick={() => setContentLang('en')}
                        >
                          English
                        </button>
                      </span>
                    ) : null}
                  </>
                )}
                {sourceUrl ? (
                  <a href={sourceUrl} target="_blank" rel="noopener noreferrer">
                    {openText}
                  </a>
                ) : null}
              </div>
            ) : null}

            <div className={styles.readBody}>
              {readView === 'digest' ? (
                digestPending ? (
                  <p className={styles.readPlaceholder}>正在生成中文导读…（首次会调用一次模型）</p>
                ) : digest?.digest ? (
                  <>
                    <MarkdownBody content={digest.digest} allowImages={false} />
                    <p className={styles.readNote}>
                      {isRepo
                        ? 'AI 依据 README 生成的中文导读，仅供快速了解，细节以原文为准。'
                        : 'AI 依据采集正文生成的中文导读，仅供快速了解，细节以原文为准。'}
                    </p>
                  </>
                ) : (
                  <>
                    <p className={styles.readPlaceholder}>
                      {digestReasonText(digest?.reason)}
                    </p>
                    {digest?.fallback_description ? (
                      <p className={styles.readNote}>{digest.fallback_description}</p>
                    ) : null}
                  </>
                )
              ) : !content ? (
                <p className={styles.readPlaceholder}>正在读取卡片内容…</p>
              ) : content.content ? (
                <>
                  {/* 原文来自外部仓库且不受我们控制，故不允许加载远程图片 */}
                  <MarkdownBody
                    content={showingZh ? (content.content_zh ?? '') : content.content}
                    allowImages={false}
                    linkBase={readmeLinkBase}
                  />
                  {showingZh ? (
                    <p className={styles.readNote}>
                      {translation?.stopped_at === 'appendix'
                        ? '译文覆盖正文与标题；附录、贡献名单与许可证不翻译，需要请切换到英文原文。'
                        : translation?.stopped_at === 'budget'
                          ? '译文覆盖正文前段（超出预算的部分未翻译），需要完整内容请切换到英文原文。'
                          : '以上为逐段中文译文，机器翻译仅供快速阅读，细节以英文原文为准。'}
                      {translation?.translated_at ? (
                        <> · 译文生成于 {translation.translated_at.slice(0, 10)}</>
                      ) : null}
                    </p>
                  ) : null}
                  {!showingZh && content.truncated ? (
                    <p className={styles.readNote}>
                      原文过长，已截断展示。
                      {sourceUrl ? (
                        <>
                          {' '}
                          <a href={sourceUrl} target="_blank" rel="noopener noreferrer">
                            查看完整版本 ↗
                          </a>
                        </>
                      ) : null}
                    </p>
                  ) : null}
                </>
              ) : (
                <p className={styles.readPlaceholder}>
                  {content.fallback_description ||
                    (isRepo
                      ? '这个仓库暂时取不到可展示的原文。'
                      : '这篇文章暂时取不到可展示的正文。')}
                </p>
              )}
            </div>

            <div className={styles.readActions}>
              {readView === 'digest' ? (
                /*
                 * 只有真有正文时才给「看原文」。文章卡片没有正文快照，这个按钮点过去
                 * 看到的还是同一段简介 —— 一个必然空转的入口，不如不给。
                 */
                hasOriginalText ? (
                  <button className="btn" type="button" onClick={() => setReadView('original')}>
                    📄 看原文
                  </button>
                ) : null
              ) : (
                <button className="btn" type="button" onClick={() => void loadDigest()}>
                  🌐 中文导读
                </button>
              )}
              <button className="btn" type="button" onClick={showCardPoints}>
                📌 卡片要点
              </button>
              <button
                className={clsx('btn', 'btn-primary')}
                type="button"
                onClick={() => void startChatting()}
              >
                {/* 已有会话时说「继续」而不是「直接」：从问答态退回来的人不该以为
                    点下去会重开一次会话、丢掉刚才的对话 */}
                {sessionId ? '💬 继续提问' : '💬 直接提问'}
              </button>
            </div>

            {/*
              「看完这篇接着看什么」：折叠在抽屉底部，不挤占正文高度。
              只在阅读态出现 —— 问答态的用户正在就当前项目提问，此时塞推荐
              会把它变成又一个分心入口。`card` 为 null（服务端恢复的会话）
              时没有 id 可查，整块不渲染。
            */}
            {card ? (
              <SimilarList
                cardId={card.id}
                active={state === 'reading'}
                onPick={(next) =>
                  navigate(`/cards/${encodeURIComponent(next.id)}`, { state: { card: next } })
                }
              />
            ) : null}
          </div>
        )}

        {state === 'explanation' && (
          <div className={styles.chatBody}>
            <ChatBubble role="assistant" content={explanation} />
            {/*
              回退入口：此前这里只有「开始提问」，进来看完要点就再也回不到原文
              （用户反馈的正是这一点）。与原文态的 .readActions 对称，两侧都能走。
            */}
            <div className={styles.explainActions}>
              <button className="btn" type="button" onClick={backToReading}>
                {hasOriginalText ? '← 返回原文' : '← 返回简介'}
              </button>
              <button
                className={clsx('btn', 'btn-primary')}
                type="button"
                onClick={() => void startChatting()}
              >
                🚀 开始提问
              </button>
            </div>
          </div>
        )}

        {state === 'chatting' && (
          <div className={styles.chatting}>
            {/*
              问答态的回顾入口。没有它，用户在对话里想对照原文只能关掉抽屉 ——
              而关掉之后抽屉里的一切（会话、对话）都没了，「对照原文再追问」这条
              最自然的路径就断了。只切视图，不动会话。
              从服务端恢复的会话没有卡片对象（card 为 null），此时无可回看，整条不渲染。
            */}
            {card ? (
              <div className={styles.chatNav}>
                <span className={styles.chatNavLabel}>回顾</span>
                <button className="mini-btn" type="button" onClick={backToReading}>
                  {hasOriginalText ? '📄 看原文' : '📄 采集简介'}
                </button>
                <button className="mini-btn" type="button" onClick={showCardPoints}>
                  📌 卡片要点
                </button>
              </div>
            ) : null}
            <div className={styles.chatBody} ref={chatBoxRef}>
              {/*
                key 不能只用 timestamp：一条 INSERT 落库的 user + assistant 拿到的是
                同一个事务时间戳（`now()`），恢复历史会话时会撞 key，React 会丢掉其中一条。
                列表只追加、不重排，因此「序号 + 角色」就是稳定且唯一的键。
              */}
              {messages.map((message, index) => (
                <ChatBubble
                  key={`${index}-${message.role}`}
                  role={message.role}
                  content={message.content}
                  error={message.error}
                />
              ))}
              {pending && <TypingBubble />}
            </div>
            <div className={styles.drawerInput}>
              <input
                type="text"
                value={question}
                disabled={pending}
                placeholder="追问细节，例如：它的核心设计思路是什么？"
                onChange={(event) => setQuestion(event.target.value)}
                onKeyDown={(event) => {
                  if (event.key === 'Enter') {
                    void send();
                  }
                }}
              />
              <button
                className={styles.send}
                type="button"
                disabled={!canSend}
                onClick={() => void send()}
              >
                ↑
              </button>
            </div>
          </div>
        )}
      </aside>
    </>
  );
}
