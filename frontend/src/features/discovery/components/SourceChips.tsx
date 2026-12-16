import clsx from 'clsx';
import { useCallback, useEffect, useRef, useState } from 'react';

import type { SourceOption } from '../../../shared/types/card';
import { MAX_ARTICLE_SOURCES } from '../api';
import styles from './SourceChips.module.css';

interface SourceChipsProps {
  options: SourceOption[];
  selected: string[];
  onToggle: (key: string) => void;
  onClear: () => void;
}

interface ScrollEdges {
  start: boolean;
  end: boolean;
}

const NO_EDGES: ScrollEdges = { start: false, end: false };

/**
 * 触屏端的边缘渐隐类名。
 * mask-image 不能靠叠加两个类实现（后声明的整条覆盖前一条），
 * 两侧都溢出时必须用一条三段式渐变，所以这里合成单个类。
 */
function fadeClass(edges: ScrollEdges, styles: Record<string, string>): string | false {
  if (edges.start && edges.end) return styles.fadeBoth;
  if (edges.start) return styles.fadeStart;
  return edges.end && styles.fadeEnd;
}

/**
 * 监听横向溢出的两侧状态，决定左右箭头是否出现。
 *
 * 三个触发源缺一不可：滚动（位置变了）、滚容器尺寸（窗口缩放 / 断点变化）、
 * 内容尺寸（来源数量增加、字体加载后宽度变化）。只监听滚动的话，
 * 首屏渲染完箭头永远不会出现。
 */
function useScrollEdges(
  scrollerRef: React.RefObject<HTMLDivElement | null>,
  listRef: React.RefObject<HTMLDivElement | null>,
): ScrollEdges {
  const [edges, setEdges] = useState<ScrollEdges>(NO_EDGES);

  useEffect(() => {
    const el = scrollerRef.current;
    if (!el) return;

    const sync = () => {
      const max = el.scrollWidth - el.clientWidth;
      // 2px 容差：分数像素缩放下 scrollLeft 到不了精确的 max
      const next: ScrollEdges = {
        start: el.scrollLeft > 2,
        end: max > 2 && el.scrollLeft < max - 2,
      };
      // 只在真正变化时 setState，否则每次滚动都触发一次重渲染
      setEdges((prev) =>
        prev.start === next.start && prev.end === next.end ? prev : next,
      );
    };

    sync();
    el.addEventListener('scroll', sync, { passive: true });
    const observer = new ResizeObserver(sync);
    observer.observe(el);
    if (listRef.current) observer.observe(listRef.current);

    return () => {
      el.removeEventListener('scroll', sync);
      observer.disconnect();
    };
  }, [scrollerRef, listRef]);

  return edges;
}

export function SourceChips({ options, selected, onToggle, onClear }: SourceChipsProps) {
  const scrollerRef = useRef<HTMLDivElement>(null);
  const listRef = useRef<HTMLDivElement>(null);
  const edges = useScrollEdges(scrollerRef, listRef);

  const nudge = useCallback((direction: 1 | -1) => {
    const el = scrollerRef.current;
    if (!el) return;
    const reduced = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    el.scrollBy({
      // 一次翻 75% 可视宽度：翻太少要连点，翻整屏会丢掉「从哪开始」的连续性
      left: direction * Math.round(el.clientWidth * 0.75),
      behavior: reduced ? 'auto' : 'smooth',
    });
  }, []);

  // 鼠标滚轮改成横滑：这排胶囊几乎必然溢出，但用户不会想到用 Shift+滚轮。
  // 必须用原生监听器 —— React 的 wheel 是 passive 的，preventDefault 无效。
  useEffect(() => {
    const el = scrollerRef.current;
    if (!el) return;

    const onWheel = (event: WheelEvent) => {
      if (event.ctrlKey || event.metaKey) return; // 交给浏览器做缩放
      if (Math.abs(event.deltaY) <= Math.abs(event.deltaX)) return; // 触控板本来就在横滑
      const max = el.scrollWidth - el.clientWidth;
      if (max <= 0) return;
      const atStart = el.scrollLeft <= 0;
      const atEnd = el.scrollLeft >= max - 1;
      // 到边界不再吞事件，否则光标停在这排上就滚不动页面了
      if ((event.deltaY < 0 && atStart) || (event.deltaY > 0 && atEnd)) return;
      event.preventDefault();
      el.scrollLeft = Math.min(max, Math.max(0, el.scrollLeft + event.deltaY));
    };

    el.addEventListener('wheel', onWheel, { passive: false });
    return () => el.removeEventListener('wheel', onWheel);
  }, []);

  return (
    <div className={styles.box}>
      <div
        ref={scrollerRef}
        className={clsx(
          styles.scroller,
          // 触屏没有箭头，边缘渐隐改由这里承担（桌面端渐变由箭头底色负责，
          // 这三个类只在 (hover: none) 下生效，桌面端不会出现双重渐隐）
          fadeClass(edges, styles),
        )}
        role="group"
        aria-label="按来源筛选"
        tabIndex={0}
      >
        <div ref={listRef} className={styles.list}>
          <button
            type="button"
            className={clsx(styles.chip, selected.length === 0 && styles.chipOn)}
            onClick={onClear}
            aria-pressed={selected.length === 0}
          >
            全部
          </button>
          {options.map((option) => {
            const active = selected.includes(option.key);
            // 勾满上限后把未选中的置灰：否则第 9 次点击会换来一句 422，
            // 用户得自己数「我到底点了几个」
            const disabled = !active && selected.length >= MAX_ARTICLE_SOURCES;
            return (
              <button
                key={option.key}
                type="button"
                className={clsx(styles.chip, active && styles.chipOn)}
                onClick={() => onToggle(option.key)}
                aria-pressed={active}
                disabled={disabled}
                title={
                  disabled
                    ? `最多选 ${MAX_ARTICLE_SOURCES} 个来源`
                    : `${option.name} · ${option.count} 篇`
                }
              >
                {option.name}
                <span className={styles.chipCount}>{option.count}</span>
              </button>
            );
          })}
        </div>
      </div>

      {edges.start && (
        <button
          type="button"
          className={clsx(styles.nav, styles.navPrev)}
          onClick={() => nudge(-1)}
          aria-label="查看前面的来源"
          title="查看前面的来源"
        >
          <span className={styles.navGlyph}>‹</span>
        </button>
      )}
      {edges.end && (
        <button
          type="button"
          className={clsx(styles.nav, styles.navNext)}
          onClick={() => nudge(1)}
          aria-label="查看后面的来源"
          title="查看后面的来源"
        >
          <span className={styles.navGlyph}>›</span>
        </button>
      )}
    </div>
  );
}
