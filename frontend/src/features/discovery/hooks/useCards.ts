import { useQuery } from '@tanstack/react-query';

import type { CardTab } from '../../../shared/types/card';
import { CARDS_PAGE_SIZE, fetchCards } from '../api';

/**
 * 某个 Tab 的卡片列表 query key
 *
 * 来源筛选进 key：换了筛选就是另一份数据，不能命中「全部」的缓存。
 * 先排序再拼：勾选顺序不影响结果集，若按点击顺序进 key，
 * 「先 OpenAI 后 xAI」和「先 xAI 后 OpenAI」会被当成两份缓存，白拉一次。
 */
export function cardsQueryKey(tab: CardTab, sources: readonly string[] = []) {
  return ['cards', tab, [...sources].sort()] as const;
}

interface UseCardsOptions {
  /** 榜单视图里卡片池不必请求（省一次 Qdrant 检索 + 首屏流量） */
  enabled?: boolean;
  /** 来源筛选（仅文章 tab 有意义）；空数组 = 全部 */
  sources?: readonly string[];
}

/**
 * 拉取指定 Tab 的卡片池
 *
 * 【为什么 tab 由调用方传入，而不是从 store 里读】store 里现在有三个视图
 * （仓库 / 文章 / 榜单），而卡片池只有两个。让 hook 自己去读 `activeView`
 * 就必然要写 `activeView === 'ranking' ? 'repo' : activeView` 这种兜底 ——
 * 兜底意味着「在榜单视图下偷偷请求仓库卡」，用户看不到，配额照样花。
 * 参数化之后，「要不要请求」这个决定留在页面层，一眼可见。
 */
export function useCards(tab: CardTab, options: UseCardsOptions = {}) {
  const { enabled = true, sources = [] } = options;

  return useQuery({
    queryKey: cardsQueryKey(tab, sources),
    queryFn: () => fetchCards(tab, CARDS_PAGE_SIZE, sources),
    staleTime: 30_000,
    // 切筛选 / 换来源时保留上一批卡片：换 key 会让 isPending 变 true，
    // 不保留的话每点一个来源整页卡片先塌成骨架屏再长回来，像卡了一下。
    placeholderData: (previous) => previous,
    enabled,
  });
}
