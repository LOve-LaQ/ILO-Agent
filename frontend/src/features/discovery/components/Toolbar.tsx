import clsx from 'clsx';

import type { CardTab, SourceOption } from '../../../shared/types/card';
import { TIME_RANGES, type TimeRange } from '../store';
import { SourceChips } from './SourceChips';
import styles from './Toolbar.module.css';

const TITLE: Record<CardTab, string> = {
  repo: '今日技术仓库',
  article: '全球技术热门文章',
};

const META: Record<CardTab, string> = {
  repo: 'GitHub 近 7 天高星仓库 · 通义千问中文摘要',
  article: '聚合 AI 实验室博客 · arXiv · Hacker News 等 · 通义千问中文摘要',
};

interface ToolbarProps {
  activeTab: CardTab;
  timeRange: TimeRange;
  onSelectRange: (range: TimeRange) => void;
  /** 与顶栏同一组操作：窄屏时顶栏放不下，改由内容区标题行承载 */
  onShuffle: () => void;
  onRefresh: () => void;
  shuffleDisabled: boolean;
  refreshDisabled: boolean;
  /**
   * 是否展示「抓取最新」。抓取是管理员专属的高成本操作，未登录 / 普通用户
   * 直接不渲染这个按钮 —— 后端 `AdminUser` 才是真正的边界，这里只是别给出误导。
   */
  canRefresh: boolean;
  /** 来源筛选：可选列表由后端下发（`/articles/sources`），前端不硬编码公司名单 */
  sourceOptions: SourceOption[];
  selectedSources: string[];
  onToggleSource: (key: string) => void;
  onClearSources: () => void;
}

export function Toolbar({
  activeTab,
  timeRange,
  onSelectRange,
  onShuffle,
  onRefresh,
  shuffleDisabled,
  refreshDisabled,
  canRefresh,
  sourceOptions,
  selectedSources,
  onToggleSource,
  onClearSources,
}: ToolbarProps) {
  return (
    <div className={styles.toolbar}>
      <div className={styles.titles}>
        <h1>{TITLE[activeTab]}</h1>
        <div className={styles.meta}>{META[activeTab]}</div>
      </div>

      {/* 仅窄屏可见（桌面端这两个按钮在顶栏）。同一组处理函数，行为完全一致。
          DOM 顺序放在时间胶囊之前：胶囊是整行宽，放前面会把操作挤到第三行 */}
      <div className={styles.actions}>
        <button
          className="icon-btn"
          type="button"
          title="换一批"
          onClick={onShuffle}
          disabled={shuffleDisabled}
        >
          ↻
        </button>
        {canRefresh && (
          <button
            className="btn btn-primary"
            type="button"
            onClick={onRefresh}
            disabled={refreshDisabled}
          >
            🛰 抓取最新
          </button>
        )}
      </div>

      {/* 时间范围仅对文章视图生效 */}
      {activeTab === 'article' && (
        <div className={styles.pillRow}>
          {TIME_RANGES.map((range) => (
            <button
              key={range.value}
              type="button"
              className={clsx(styles.pill, timeRange === range.value && styles.on)}
              onClick={() => onSelectRange(range.value)}
            >
              {range.label}
            </button>
          ))}
        </div>
      )}

      {/* 来源筛选（仅文章视图）。选项来自后端，条数是知识库里真实的数量 ——
          某个源连续抓取失败时不会还挂着一个点了必然空页的按钮。
          多选是硬过滤（后端按 source_platform 过滤），不是排序权重。 */}
      {activeTab === 'article' && sourceOptions.length > 0 && (
        <SourceChips
          options={sourceOptions}
          selected={selectedSources}
          onToggle={onToggleSource}
          onClear={onClearSources}
        />
      )}
    </div>
  );
}
