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

/** 知识库为空时的引导态：标题说清现状，正文只给一个能执行的下一步 */
export function EmptyState({ canRefresh = false, filtered = false, onClearFilters }: EmptyStateProps) {
  if (filtered) {
    return (
      <div className={styles.empty}>
        <div className={styles.big}>🔍</div>
        <h2 className={styles.title}>选中的来源暂时没有文章</h2>
        <p className={styles.desc}>换个来源，或清空筛选看看全部文章。</p>
        {onClearFilters && (
          <button className={`btn btn-primary ${styles.action}`} type="button" onClick={onClearFilters}>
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
        <>
          <h2 className={styles.title}>知识库还是空的</h2>
          <p className={styles.desc}>
            点右上角「抓取最新」拉取第一批技术卡片；抓完会在这里按中文摘要展示。
          </p>
        </>
      ) : (
        <>
          <h2 className={styles.title}>内容正在准备中</h2>
          <p className={styles.desc}>
            首批技术卡片还在采集与整理，稍后刷新看看。
            <br />
            也可以先去「榜单」逛逛近期上升最快的开源项目。
          </p>
        </>
      )}
    </div>
  );
}
