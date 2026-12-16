import { Link } from 'react-router-dom';

import { catLabel } from '../../../shared/lib/format';
import styles from './FeedGuide.module.css';

/** localStorage 键：用户收起过欢迎引导后不再打扰 */
const GUIDE_DISMISS_KEY = 'ilo.welcome.dismissed.v1';

export function isGuideDismissed(): boolean {
  try {
    return window.localStorage.getItem(GUIDE_DISMISS_KEY) === '1';
  } catch {
    // 隐私模式下 storage 不可用：当首次访问处理，只多显示一次，不能因此抛错
    return false;
  }
}

export function rememberGuideDismissed(): void {
  try {
    window.localStorage.setItem(GUIDE_DISMISS_KEY, '1');
  } catch {
    /* 存不进去就下次再见一次引导，不影响使用 */
  }
}

interface FirstVisitGuideProps {
  isAuthenticated: boolean;
  onDismiss: () => void;
}

/**
 * 首次访问的欢迎引导：一句话定位 + 三步用法 + 下一步动作。
 *
 * 只在本地没有「已收起」标记时出现，用户点任意关闭入口后就写 localStorage，
 * 之后访问不再打扰 —— 引导不该变成每天压在内容上面的横幅。
 */
export function FirstVisitGuide({ isAuthenticated, onDismiss }: FirstVisitGuideProps) {
  return (
    <section className={styles.guide} aria-label="新手指引">
      <button
        className={styles.close}
        type="button"
        onClick={onDismiss}
        aria-label="收起引导"
        title="收起引导"
      >
        ✕
      </button>

      <div className={styles.guideHead}>
        <span className={styles.badge}>新手指引</span>
        <h2 className={styles.guideTitle}>每天 5 分钟，只看和你相关的开源新东西</h2>
      </div>
      <p className={styles.guideDesc}>
        ILO 主动抓取 GitHub / Hacker News / AI 实验室的新项目，用中文讲清它是什么、值不值得看。
      </p>

      <ol className={styles.steps}>
        <li>
          <b>看</b>每天推荐值得关注的卡片，换一批只看新的
        </li>
        <li>
          <b>学</b>点「开始学习」看中文讲解与原文快照
        </li>
        <li>
          <b>藏</b>🔖 收藏 + 分类 + 待看/已读，沉淀资料库
        </li>
      </ol>

      <div className={styles.guideActions}>
        {isAuthenticated ? (
          <button className={styles.primary} type="button" onClick={onDismiss}>
            开始探索
          </button>
        ) : (
          <>
            <Link className={styles.primary} to="/register">
              注册并选择兴趣方向
            </Link>
            <Link className={styles.ghost} to="/login?redirect=%2F">
              已有账号，登录
            </Link>
            <button className={styles.textBtn} type="button" onClick={onDismiss}>
              先随便看看
            </button>
          </>
        )}
      </div>
    </section>
  );
}

interface FeedReasonBarProps {
  /** 本页是否有卡片带回了 recommendation_reason（后端只有个性化命中时才下发） */
  personalized: boolean;
  isAuthenticated: boolean;
  /** 用户在 onboarding 选的方向 key（如 ai_ml / backend） */
  topics: readonly string[];
}

/**
 * 卡片流上方的「推荐依据」说明条。
 *
 * 后端匿名/无画像时回退随机抽样，卡片上没有「为你推荐」理由。没有这一条，
 * 首次访问者只会看到一屏随机卡片，不知道这个网站「懂我」是它的核心能力。
 */
export function FeedReasonBar({ personalized, isAuthenticated, topics }: FeedReasonBarProps) {
  const labels = topics.map((topic) => catLabel(topic)).filter(Boolean);
  const topicText = labels.length > 0 ? `「${labels.join('、')}」` : '';

  if (personalized) {
    return (
      <div className={styles.reasonBar} role="status">
        <span className={styles.reasonIcon}>✨</span>
        <span>
          已按
          {labels.length > 0 ? `你的兴趣${topicText}` : '你的阅读与收藏行为'}
          排序，卡片上的「为你推荐」说明推荐依据
        </span>
      </div>
    );
  }

  if (isAuthenticated) {
    return (
      <div className={styles.reasonBar} role="status">
        <span className={styles.reasonIcon}>🎲</span>
        <span>
          当前为精选推荐
          {labels.length > 0
            ? `，正按你的兴趣${topicText}建立排序`
            : '；多学几张、收藏几张，推荐就会按你的兴趣排序'}
        </span>
      </div>
    );
  }

  return (
    <div className={styles.reasonBar} role="status">
      <span className={styles.reasonIcon}>🎲</span>
      <span>
        当前为随机精选 ·{' '}
        <Link className={styles.reasonLink} to="/login?redirect=%2F">
          登录
        </Link>
        后选择兴趣方向，这里会按你的兴趣排序，并给每张卡片写出推荐理由
      </span>
    </div>
  );
}
