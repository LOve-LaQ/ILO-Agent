import styles from './EmptyState.module.css';

interface EmptyStateProps {
  /**
   * 是否具备抓取权限。知识库为空时，只有管理员能自己动手拉数据；
   * 对普通访客说「点右上角抓取最新」等于指了个不存在的按钮。
   */
  canRefresh?: boolean;
  /**
   * 当前是否处于来源筛选态。
   *
   * 「库是空的」和「这个筛选没命中」是两件事：前者要人去抓数据，后者只要换个
   * 筛选就行。共用一句「知识库还在准备中」会把用户引到错误的动作上。
   */
  filtered?: boolean;
  /** 清空筛选（仅 filtered 时有意义） */
  onClearFilters?: () => void;
}

/** 知识库为空时的引导态 */
export function EmptyState({ canRefresh = false, filtered = false, onClearFilters }: EmptyStateProps) {
  if (filtered) {
    return (
      <div className={styles.empty}>
        <div className={styles.big}>🔍</div>
        <p>选中的来源暂时没有文章</p>
        {onClearFilters && (
          <button className="btn" type="button" onClick={onClearFilters}>
            查看全部来源
          </button>
        )}
      </div>
    );
  }

  return (
    <div className={styles.empty}>
      <div className={styles.big}>🛰</div>
      {canRefresh ? (
        <p>知识库还是空的，点右上角「抓取最新」拉取第一批技术卡片</p>
      ) : (
        <p>知识库还在准备中，稍后再来刷新看看</p>
      )}
    </div>
  );
}
