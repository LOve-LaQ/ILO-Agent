import { keepPreviousData, useQuery } from '@tanstack/react-query';

import type { TrendingScope } from '../../../shared/types/card';
import { fetchTrendingRanking } from '../api';

/** 官方日榜 query key：scope 与日期都必须进 key，否则切日期会看到上一天的快照 */
export function trendingQueryKey(scope: TrendingScope, day: string | null) {
  return ['ranking', 'trending', scope, day ?? 'latest'] as const;
}

/**
 * 拉取 GitHub 官方日榜（每日快照）
 *
 * - 数据一天才更新一次，`staleTime` 放 10 分钟：切回来不重复请求，但当天
 *   首次抓取完成后刷新页面也能看到新快照
 * - 切日期/切 scope 保留上一份结果，避免整块闪成骨架
 */
export function useTrendingRanking(scope: TrendingScope, day: string | null) {
  return useQuery({
    queryKey: trendingQueryKey(scope, day),
    queryFn: () => fetchTrendingRanking(scope, day ?? undefined),
    staleTime: 10 * 60_000,
    placeholderData: keepPreviousData,
  });
}
