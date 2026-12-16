import { useCallback, useEffect, useState, type ReactNode } from 'react';

import { useToastStore } from '../../components/ui/toastStore';
import { ApiError } from '../../shared/api/client';
import type { CardTab, TechCard } from '../../shared/types/card';
import { LearningDrawer } from '../learning/components/LearningDrawer';
import { useLearningSession } from '../learning/hooks/useLearningSession';
import { CardGrid } from './components/CardGrid';
import { EmptyState } from './components/EmptyState';
import { ErrorState } from './components/ErrorState';
import {
  FeedReasonBar,
  FirstVisitGuide,
  isGuideDismissed,
  rememberGuideDismissed,
} from './components/FeedGuide';
import { NavBar } from './components/NavBar';
import { RankingPanel } from './components/RankingPanel';
import { SearchPanel } from './components/SearchPanel';
import { RefreshOverlay } from './components/RefreshOverlay';
import { SkeletonGrid } from './components/SkeletonGrid';
import { Toolbar } from './components/Toolbar';
import styles from './DiscoveryPage.module.css';
import { useCards } from './hooks/useCards';
import { useArticleSources } from './hooks/useArticleSources';
import { useRefreshCards } from './hooks/useRefreshCards';
import { timeRangeLabel, useDiscoveryStore, type TimeRange } from './store';

interface DiscoveryPageProps {
  /** 账号区域插槽，由组合根注入（发现页本身不依赖 auth feature） */
  accountSlot?: ReactNode;
  /**
   * 当前用户是否管理员。抓取是管理员专属的高成本操作（后端 `AdminUser` 校验），
   * 非管理员不渲染「抓取最新」按钮 —— 发现页同样不 import auth，由组合根传值。
   */
  isAdmin?: boolean;
  /** 是否已登录（组合根传入）：决定引导文案给出「注册/登录」还是「开始探索」 */
  isAuthenticated?: boolean;
  /** 登录用户在 onboarding 选择的兴趣方向 key（用于说明推荐依据） */
  interestTopics?: string[];
}

/**
 * 发现页：导航 + 操作条 + 卡片流（仓库 / 文章 / 榜单）+ 抓取进度 + 学习抽屉。
 *
 * 【为什么榜单和卡片共用一个页面而不是新开路由】三者共用同一套导航、账号区、
 * 抓取进度与学习抽屉，新开路由会让「切页」变成整页重挂载（抽屉关闭、滚动丢失）。
 * 而且它们回答的是同一个问题：**现在有什么值得学** —— 卡片是随机抽样，
 * 榜单是排名，只是同一件事的两种看法。
 */
export function DiscoveryPage({
  accountSlot,
  isAdmin = false,
  isAuthenticated = false,
  interestTopics = [],
}: DiscoveryPageProps) {
  const activeView = useDiscoveryStore((state) => state.activeView);
  const timeRange = useDiscoveryStore((state) => state.timeRange);
  const articleSources = useDiscoveryStore((state) => state.articleSources);
  const counts = useDiscoveryStore((state) => state.counts);
  const setActiveView = useDiscoveryStore((state) => state.setActiveView);
  const setTimeRange = useDiscoveryStore((state) => state.setTimeRange);
  const toggleArticleSource = useDiscoveryStore((state) => state.toggleArticleSource);
  const clearArticleSources = useDiscoveryStore((state) => state.clearArticleSources);
  const setCount = useDiscoveryStore((state) => state.setCount);
  const showToast = useToastStore((state) => state.show);

  // 榜单与搜索不参与卡片请求：`activeView` 是四个视图，`tab` 只是其中属于卡片池的两个。
  // 分开类型（HomeView / CardTab）是为了让 fetchCards('ranking') 在编译期就不成立。
  const tab: CardTab = activeView === 'repo' || activeView === 'article' ? activeView : 'repo';
  // 两个「辅助视图」都自带刷新入口，且都不属于知识库（不参与总数角标）
  const isAuxView = activeView === 'ranking' || activeView === 'search';

  const { data, isPending, isError, error, isFetching, refetch } = useCards(tab, {
    enabled: !isAuxView,
    // 来源筛选只作用于文章 tab：仓库卡片没有「公司」这个维度，传进去反而会污染查询键
    sources: tab === 'article' ? articleSources : [],
  });
  const { options: sourceOptions } = useArticleSources(tab === 'article' && !isAuxView);
  const { refreshing, progress, run: runRefresh } = useRefreshCards(tab);
  const { startLearning } = useLearningSession();

  const items = data?.items ?? [];
  const total = data?.total;

  // 把知识库总数回填到导航角标（未拉取过的 Tab 保持 –）
  // 筛选态下 total 是「筛完的条数」，不能拿去覆盖角标 —— 否则勾一个公司，
  // 顶部的「文章 320」会变成「文章 12」，看起来像数据丢了。
  useEffect(() => {
    if (!isAuxView && typeof total === 'number' && !(tab === 'article' && articleSources.length > 0)) {
      setCount(tab, total);
    }
  }, [isAuxView, tab, total, articleSources, setCount]);

  const handleShuffle = useCallback(async () => {
    await refetch();
    showToast('已为你换一批内容');
  }, [refetch, showToast]);

  const handleSelectRange = useCallback(
    (range: TimeRange) => {
      if (range === timeRange) return;
      setTimeRange(range);
      showToast(`已切换为「${timeRangeLabel(range)}」热榜`);
    },
    [timeRange, setTimeRange, showToast],
  );

  const handleStartLearning = useCallback(
    (card: TechCard) => {
      void startLearning(card);
    },
    [startLearning],
  );

  const showSkeleton = isPending && !refreshing;
  const hasItems = items.length > 0;
  const errorMessage = error instanceof ApiError ? error.message : '加载失败，请稍后重试';

  // 首次访问引导：localStorage 没有「已收起」标记时才展示；点任意关闭入口即永久收起。
  // 用惰性初始化而不是 effect，避免首帧闪一下再消失。
  const [showGuide, setShowGuide] = useState(() => !isGuideDismissed());
  const dismissGuide = useCallback(() => {
    rememberGuideDismissed();
    setShowGuide(false);
  }, []);

  // 个性化是否生效以数据为准：后端只有按画像排序命中时才给卡片写 recommend_reason
  const personalized = items.some((item) => Boolean(item.recommend_reason));

  return (
    <>
      <NavBar
        activeView={activeView}
        counts={counts}
        onSwitchView={setActiveView}
        onShuffle={() => void handleShuffle()}
        onRefresh={() => void runRefresh()}
        shuffleDisabled={isFetching}
        refreshDisabled={refreshing}
        actionsVisible={!isAuxView}
        canRefresh={isAdmin}
        accountSlot={accountSlot}
      />

      <main className="wrap">
        {activeView === 'ranking' ? (
          <RankingPanel />
        ) : activeView === 'search' ? (
          <SearchPanel />
        ) : (
          <>
            {showGuide && !isError && (
              <FirstVisitGuide isAuthenticated={isAuthenticated} onDismiss={dismissGuide} />
            )}

            <Toolbar
              activeTab={tab}
              timeRange={timeRange}
              onSelectRange={handleSelectRange}
              onShuffle={() => void handleShuffle()}
              onRefresh={() => void runRefresh()}
              shuffleDisabled={isFetching}
              refreshDisabled={refreshing}
              canRefresh={isAdmin}
              sourceOptions={sourceOptions}
              selectedSources={articleSources}
              onToggleSource={toggleArticleSource}
              onClearSources={clearArticleSources}
            />

            {!isError && hasItems && (
              <FeedReasonBar
                personalized={personalized}
                isAuthenticated={isAuthenticated}
                topics={interestTopics}
              />
            )}

            {showSkeleton && <SkeletonGrid />}
            {!isPending && !isError && hasItems && (
              <CardGrid items={items} onStartLearning={handleStartLearning} />
            )}
            {!isPending && !isError && !hasItems && (
              <EmptyState
                canRefresh={isAdmin}
                filtered={tab === 'article' && articleSources.length > 0}
                onClearFilters={clearArticleSources}
              />
            )}
            {isError && <ErrorState message={errorMessage} onRetry={() => void refetch()} />}
          </>
        )}

        <div className={styles.footNote}>
          ILO 技术情报官 · 内容由 DeepSeek 讲解 · 通义千问摘要/向量化
        </div>
      </main>

      {refreshing && <RefreshOverlay progress={progress} />}
      <LearningDrawer />
    </>
  );
}
