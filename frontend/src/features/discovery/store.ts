import { create } from 'zustand';

import type {
  CardTab,
  HomeView,
  RankingSource,
  RankingWindow,
  SearchSort,
  TrendingScope,
} from '../../shared/types/card';

export type TimeRange = 'day' | 'week' | 'month';

export const TIME_RANGES: ReadonlyArray<{ value: TimeRange; label: string }> = [
  { value: 'day', label: '当日' },
  { value: 'week', label: '当周' },
  { value: 'month', label: '当月' },
];

export function timeRangeLabel(range: TimeRange): string {
  return TIME_RANGES.find((item) => item.value === range)?.label ?? range;
}

/** 榜单数据源：新星榜（Search API 实时查询） / 官方日榜（Trending 每日快照） */
export const RANKING_SOURCES: ReadonlyArray<{ value: RankingSource; label: string }> = [
  { value: 'rising', label: '新星榜' },
  { value: 'trending', label: '官方日榜' },
];

/** 官方日榜的两个 scope：全语言榜 / 中文社区榜 */
export const TRENDING_SCOPES: ReadonlyArray<{ value: TrendingScope; label: string }> = [
  { value: 'all', label: '全语言' },
  { value: 'zh', label: '中文社区' },
];

/** 榜单窗口只有两档：窗口数一多，缓存键与「口径」文案都会跟着膨胀 */
export const RANKING_WINDOWS: ReadonlyArray<{ value: RankingWindow; label: string }> = [
  { value: 'week', label: '本周' },
  { value: 'month', label: '本月' },
];

/** 搜索排序只有两档：多一个值就多一倍后端缓存键与 GitHub 请求 */
export const SEARCH_SORTS: ReadonlyArray<{ value: SearchSort; label: string }> = [
  { value: 'stars', label: '按星数' },
  { value: 'updated', label: '按更新' },
];

/** 星数门槛（0 表示不限制）。用固定档位而不是自由输入：自由输入会让缓存键爆炸 */
export const SEARCH_MIN_STARS: ReadonlyArray<{ value: number; label: string }> = [
  { value: 0, label: '不限' },
  { value: 100, label: '100+' },
  { value: 1000, label: '1k+' },
  { value: 10000, label: '10k+' },
];

const VIEWS: readonly HomeView[] = ['repo', 'article', 'ranking', 'search'];

/**
 * 从 URL 读初始视图与关键词，支持 `/?view=search&q=llm agent` 直接落地。
 *
 * 只做「URL -> state」单向：搜索和榜单都是轻交互，双向同步会把每次点标签都
 * 变成一次 history push（浏览器后退键开始在四个视图之间来回跳，反而更难用）。
 * 单向读取解决的是两个真实场景：把某次搜索的链接发给别人、演示时一步到位。
 */
function initialView(): HomeView {
  const view = new URLSearchParams(window.location.search).get('view');
  return VIEWS.find((item) => item === view) ?? 'repo';
}

function initialKeyword(): string {
  return (new URLSearchParams(window.location.search).get('q') ?? '').trim().slice(0, 64);
}

/** `/?view=ranking&source=trending` 直接落在官方日榜：演示 / 分享链接用 */
function initialRankingSource(): RankingSource {
  const source = new URLSearchParams(window.location.search).get('source');
  return source === 'trending' ? 'trending' : 'rising';
}

interface DiscoveryState {
  /** 当前视图：仓库 / 文章 / 榜单 */
  activeView: HomeView;
  /** 文章视图的时间范围（仅影响 refresh-articles） */
  timeRange: TimeRange;
  /**
   * 文章视图的来源筛选（`source_platform` 键，如 lab_openai）。
   * 空数组 = 全部来源；多选是硬约束（后端过滤），不是排序权重。
   */
  articleSources: string[];
  /** 榜单窗口。与文章的时间胶囊分开存：两者语义不同（一个决定抓取范围，
   *  一个只是展示口径），共用一个字段迟早会互相污染 */
  rankingWindow: RankingWindow;
  /** 榜单语言筛选，'all' 为全部；可选值由后端响应下发，前端不维护列表 */
  rankingLanguage: string;
  /** 榜单数据源：新星榜（实时）/ 官方日榜（每日快照） */
  rankingSource: RankingSource;
  /** 官方日榜 scope：全语言 / 中文社区 */
  trendingScope: TrendingScope;
  /** 官方日榜快照日期（YYYY-MM-DD）；null = 跟随最新一天 */
  trendingDay: string | null;
  /** 搜索条件统一放 store：切到榜单再切回搜索时，用户不该丢掉刚输入的关键词 */
  searchKeyword: string;
  searchLanguage: string;
  searchMinStars: number;
  searchSort: SearchSort;
  /** 各 Tab 的知识库总数，用于导航角标；未拉取过的 Tab 显示 – */
  counts: Partial<Record<CardTab, number>>;
  setActiveView: (view: HomeView) => void;
  setTimeRange: (range: TimeRange) => void;
  /** 勾选/取消一个来源；前端不限制上限，超量由后端 422 兜住并提示 */
  toggleArticleSource: (key: string) => void;
  clearArticleSources: () => void;
  setRankingWindow: (window: RankingWindow) => void;
  setRankingLanguage: (language: string) => void;
  setRankingSource: (source: RankingSource) => void;
  /** 切 scope 时同时回到「最新一天」，避免拿着 A 榜的日期去查 B 榜 */
  setTrendingScope: (scope: TrendingScope) => void;
  setTrendingDay: (day: string | null) => void;
  setSearchKeyword: (keyword: string) => void;
  setSearchLanguage: (language: string) => void;
  setSearchMinStars: (minStars: number) => void;
  setSearchSort: (sort: SearchSort) => void;
  setCount: (tab: CardTab, total: number) => void;
}

export const useDiscoveryStore = create<DiscoveryState>((set) => ({
  activeView: initialView(),
  timeRange: 'day',
  articleSources: [],
  rankingWindow: 'week',
  rankingLanguage: 'all',
  rankingSource: initialRankingSource(),
  trendingScope: 'all',
  trendingDay: null,
  searchKeyword: initialKeyword(),
  searchLanguage: 'all',
  searchMinStars: 0,
  searchSort: 'stars',
  counts: {},

  setActiveView: (view) =>
    set((state) => (state.activeView === view ? state : { activeView: view })),

  setTimeRange: (range) => set((state) => (state.timeRange === range ? state : { timeRange: range })),

  toggleArticleSource: (key) =>
    set((state) => {
      const next = state.articleSources.includes(key)
        ? state.articleSources.filter((item) => item !== key)
        : [...state.articleSources, key];
      return { articleSources: next };
    }),

  clearArticleSources: () =>
    set((state) => (state.articleSources.length === 0 ? state : { articleSources: [] })),

  setRankingWindow: (window) =>
    set((state) => (state.rankingWindow === window ? state : { rankingWindow: window })),

  setRankingLanguage: (language) =>
    set((state) =>
      state.rankingLanguage === language ? state : { rankingLanguage: language },
    ),

  setRankingSource: (source) =>
    set((state) => (state.rankingSource === source ? state : { rankingSource: source })),

  setTrendingScope: (scope) =>
    set((state) =>
      state.trendingScope === scope && state.trendingDay === null
        ? state
        : { trendingScope: scope, trendingDay: null },
    ),

  setTrendingDay: (day) =>
    set((state) => (state.trendingDay === day ? state : { trendingDay: day })),

  setSearchKeyword: (keyword) =>
    set((state) => (state.searchKeyword === keyword ? state : { searchKeyword: keyword })),

  setSearchLanguage: (language) =>
    set((state) => (state.searchLanguage === language ? state : { searchLanguage: language })),

  setSearchMinStars: (minStars) =>
    set((state) => (state.searchMinStars === minStars ? state : { searchMinStars: minStars })),

  setSearchSort: (sort) =>
    set((state) => (state.searchSort === sort ? state : { searchSort: sort })),

  setCount: (tab, total) =>
    set((state) =>
      state.counts[tab] === total ? state : { counts: { ...state.counts, [tab]: total } },
    ),
}));
