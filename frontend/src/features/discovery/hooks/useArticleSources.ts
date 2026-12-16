import { useQuery } from '@tanstack/react-query';

import type { SourceOption } from '../../../shared/types/card';
import { fetchArticleSources } from '../api';

/** 来源列表缓存 key；抓取成功后需显式失效（见 useRefreshCards） */
export const articleSourcesKey = ['article-sources'] as const;

/**
 * 文章筛选条的来源选项（后端下发，含每个来源的真实条数）
 *
 * `staleTime` 给到 5 分钟：来源清单只在抓取新文章后才变化，而抓取本身是
 * 管理员低频操作。筛选条跟着每次进页重新拉一份纯属浪费一次全量聚合。
 * 代价是抓取成功后必须主动 invalidate，否则筛选条上的条数会陈旧最多 5 分钟。
 */
export function useArticleSources(enabled = true) {
  const query = useQuery({
    queryKey: articleSourcesKey,
    queryFn: fetchArticleSources,
    staleTime: 5 * 60_000,
    enabled,
  });

  const options: SourceOption[] = query.data?.items ?? [];
  return { options, isPending: query.isPending, isError: query.isError };
}
