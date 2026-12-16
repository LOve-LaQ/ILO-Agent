import styles from './SkeletonGrid.module.css';

/** 首屏骨架卡数量：2 列 × 3 行，接近一屏能看到的卡片量 */
const SKELETON_COUNT = 6;

/**
 * 首屏加载骨架屏。
 *
 * 结构与真实卡片对齐（头部 / 摘要三行 / 标签 / 页脚）：先占住最终布局的尺寸，
 * 数据回来时卡片不会把页面从「一根横条」突然撑成「双列卡片」造成跳动。
 */
export function SkeletonGrid() {
  return (
    <div className={styles.skeleton} aria-busy="true" aria-label="正在加载推荐内容">
      {Array.from({ length: SKELETON_COUNT }, (_, index) => (
        <div key={index} className={styles.skCard}>
          <div className={styles.skHead}>
            <span className={styles.skDot} />
            <span className={styles.skName} />
          </div>
          <div className={styles.skLines}>
            <span className={styles.skLine} />
            <span className={styles.skLine} />
            <span className={`${styles.skLine} ${styles.skLineShort}`} />
          </div>
          <div className={styles.skTags}>
            <span className={styles.skTag} />
            <span className={styles.skTag} />
          </div>
          <div className={styles.skFoot}>
            <span className={styles.skMetric} />
            <span className={styles.skBtn} />
          </div>
        </div>
      ))}
    </div>
  );
}
