import clsx from 'clsx';

import { RANKING_SOURCES, useDiscoveryStore } from '../store';
import { RisingPanel } from './RisingPanel';
import { TrendingPanel } from './TrendingPanel';
import styles from './RankingPanel.module.css';

/**
 * GitHub 榜单面板（外层壳：只负责数据源切换）
 *
 * 两个子面板回答不同问题，不混在一个列表里：
 * - 新星榜（Search API）：近 7/30 天**新建**仓库按日均涨星排 → 找值得学的新项目
 * - 官方日榜（Trending 每日快照）：GitHub 官方 `stars today` → 看今天大家在收藏什么
 *
 * 拆成壳 + 两个子组件的原因：两者的筛选维度（窗口/语言 vs scope/日期）、
 * 数据来源（实时查询 vs 本地快照）和降级语义完全不同，塞进一个组件只会
 * 让状态互相污染。
 */
export function RankingPanel() {
  const source = useDiscoveryStore((state) => state.rankingSource);
  const setSource = useDiscoveryStore((state) => state.setRankingSource);

  return (
    <section className={styles.panel} aria-label="GitHub 榜单">
      <div className={styles.sourceBar}>
        <div className={styles.seg} role="group" aria-label="榜单数据源">
          {RANKING_SOURCES.map((item) => (
            <button
              key={item.value}
              type="button"
              className={clsx(styles.segBtn, source === item.value && styles.segOn)}
              onClick={() => setSource(item.value)}
            >
              {item.label}
            </button>
          ))}
        </div>
        <span className={styles.sourceHint}>
          {source === 'rising'
            ? 'GitHub Search API · 近 7/30 天新建仓库 · 实时查询'
            : 'github.com/trending 每日快照 · 官方 stars today · 每天 UTC 00:20 抓取'}
        </span>
      </div>
      {source === 'trending' ? <TrendingPanel /> : <RisingPanel />}
    </section>
  );
}
