import clsx from 'clsx';
import { useMemo } from 'react';

import { fmtRelative, fmtStars, langColor } from '../../../shared/lib/format';
import { useTrendingRanking } from '../hooks/useTrendingRanking';
import { TRENDING_SCOPES, useDiscoveryStore } from '../store';
import styles from './RankingPanel.module.css';

/** 2026-12-17 -> 12-17；完整日期放 title 里 */
function shortDay(day: string): string {
  return day.length >= 10 ? day.slice(5) : day;
}

/**
 * GitHub 官方日榜（日收藏增长榜）
 *
 * 【口径】数字直接沿用 github.com/trending 页面上的 `stars today`，
 * 不是本站用 star 总数做的差分；只覆盖官方榜单上的项目（约 12~25 条/天）。
 *
 * 【为什么读快照而不是实时抓】页面每天才换一次榜，实时抓既慢又会被页面
 * 改版/风控拖垮。后端每天 UTC 00:20 归档一次，这里只读本地表；当天还没抓
 * 到时展示最近一次成功快照，并在提示条里写明数据日期。
 */
export function TrendingPanel() {
  const scope = useDiscoveryStore((state) => state.trendingScope);
  const day = useDiscoveryStore((state) => state.trendingDay);
  const setScope = useDiscoveryStore((state) => state.setTrendingScope);
  const setDay = useDiscoveryStore((state) => state.setTrendingDay);

  const { data, isPending, isError, error, isFetching, refetch } = useTrendingRanking(scope, day);

  const items = data?.items ?? [];
  // 每根星条按榜首的「当日新增」对齐：总 star 数反映的是历史积累，不是今天的增长
  const maxToday = useMemo(
    () => Math.max(...items.map((item) => item.stars_today), 1),
    [items],
  );

  const unavailable = data?.source === 'unavailable';
  const degraded = unavailable || Boolean(data?.stale);
  const showSkeleton = isPending && items.length === 0;
  const availableDays = data?.available_days ?? [];
  const selectedDay = day ?? availableDays[0] ?? null;

  return (
    <>
      <header className={styles.head} style={{ marginTop: 14 }}>
        <div className={styles.headText}>
          <h1 className={styles.title}>
            <span className={styles.trophy}>🔥</span> GitHub 官方日榜
          </h1>
          <div className={styles.meta}>
            {data?.day
              ? `${data.day}（UTC）快照 · 按 GitHub 官方「stars today」排序`
              : '每日 UTC 00:20 抓取 github.com/trending'}
          </div>
        </div>

        <div className={styles.headActions}>
          {isFetching && <span className={styles.busy}>更新中…</span>}
          <div className={styles.seg} role="group" aria-label="榜单范围">
            {TRENDING_SCOPES.map((item) => (
              <button
                key={item.value}
                type="button"
                className={clsx(styles.segBtn, scope === item.value && styles.segOn)}
                onClick={() => setScope(item.value)}
              >
                {item.label}
              </button>
            ))}
          </div>
          <button
            className="icon-btn"
            type="button"
            title="重新读取快照"
            onClick={() => void refetch()}
            disabled={isFetching}
          >
            ↻
          </button>
        </div>
      </header>

      {/* 日期切换：只列后端给的最近有快照的日期，没有历史数据时不渲染空壳 */}
      {availableDays.length > 1 && (
        <div className={styles.chips} role="group" aria-label="快照日期">
          {availableDays.map((d) => (
            <button
              key={d}
              type="button"
              title={d}
              className={clsx(styles.chip, selectedDay === d && styles.chipOn)}
              onClick={() => setDay(d === availableDays[0] ? null : d)}
            >
              {shortDay(d)}
            </button>
          ))}
        </div>
      )}

      {data?.note && (
        <div className={clsx(styles.notice, degraded && styles.noticeWarn)}>{data.note}</div>
      )}

      {showSkeleton && (
        <ol className={styles.list}>
          {Array.from({ length: 6 }, (_, index) => (
            <li key={index} className={styles.skeletonRow}>
              <span className={styles.skeletonRank} />
              <span className={styles.skeletonMain} />
              <span className={styles.skeletonStars} />
            </li>
          ))}
        </ol>
      )}

      {isError && (
        <div className={styles.errorBox}>
          <p>{error instanceof Error ? error.message : '官方日榜加载失败'}</p>
          <button className="btn btn-primary" type="button" onClick={() => void refetch()}>
            重试
          </button>
        </div>
      )}

      {!showSkeleton && !isError && items.length === 0 && (
        <div className={styles.errorBox}>
          <p>
            {unavailable
              ? '还没有这天的官方日榜快照，每天 UTC 00:20 自动抓取，稍后再来看。'
              : '暂时拿不到官方日榜数据。'}
          </p>
          <button className="btn btn-primary" type="button" onClick={() => void refetch()}>
            再试一次
          </button>
        </div>
      )}

      {items.length > 0 && (
        <ol className={clsx(styles.list, isFetching && styles.listBusy)}>
          {items.map((item) => (
            <li key={`${item.full_name}-${item.rank}`} className={styles.row}>
              <span
                className={styles.bar}
                aria-hidden="true"
                style={{ width: `${Math.max(4, (item.stars_today / maxToday) * 100)}%` }}
              />
              <span
                className={clsx(
                  styles.rank,
                  item.rank === 1 && styles.rank1,
                  item.rank === 2 && styles.rank2,
                  item.rank === 3 && styles.rank3,
                )}
              >
                {item.rank}
              </span>

              <div className={styles.main}>
                <div className={styles.nameRow}>
                  <a
                    className={styles.repo}
                    href={item.url}
                    target="_blank"
                    rel="noreferrer noopener"
                    title={item.full_name}
                  >
                    {item.full_name}
                  </a>
                  {item.sponsored && (
                    <span
                      className={styles.promo}
                      title="GitHub Trending 页面上的赞助推广位，原样保留"
                    >
                      推广
                    </span>
                  )}
                  {item.has_explanation && (
                    <span
                      className={styles.explained}
                      title="这个仓库已在知识库中，仓库页可以读到中文解读"
                    >
                      已解读
                    </span>
                  )}
                </div>
                {(item.summary_cn || item.description) && (
                  <p className={styles.desc}>{item.summary_cn || item.description}</p>
                )}
                <div className={styles.sub}>
                  {item.language && (
                    <span className={styles.lang}>
                      <i style={{ background: langColor(item.language) }} />
                      {item.language}
                    </span>
                  )}
                  <span>累计 ★ {fmtStars(item.stars_total)}</span>
                </div>
              </div>

              <div className={styles.numbers}>
                <span className={styles.today}>+{fmtStars(item.stars_today)}</span>
                <span className={styles.rate}>今日新增</span>
              </div>
            </li>
          ))}
        </ol>
      )}

      <footer className={styles.foot}>
        <span>
          数据来自 github.com/trending ·{' '}
          {data?.captured_at ? `抓取于 ${fmtRelative(data.captured_at)}` : '每日快照'}
        </span>
        {data?.item_count ? <span>当日共 {data.item_count} 个上榜项目</span> : null}
      </footer>
    </>
  );
}
