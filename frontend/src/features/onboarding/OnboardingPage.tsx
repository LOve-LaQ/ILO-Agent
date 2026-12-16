import { useEffect, useState } from 'react';
import { useQuery } from '@tanstack/react-query';

import { useToastStore } from '../../components/ui/toastStore';
import { ApiError } from '../../shared/api/client';
import { fetchInterests, meKeys, saveInterests } from '../../shared/api/me';
import styles from './OnboardingPage.module.css';

interface OnboardingPageProps {
  /** 保存成功后的收尾（更新登录态里的 user、跳转首页由组合层负责），传回最终 topics */
  onFinished: (topics: string[]) => void;
}

/**
 * 新用户兴趣引导页。
 *
 * 【为什么必须有】个性化推荐靠兴趣向量；新账号没有任何浏览/收藏/学习行为，
 * 画像只能为空，首页就是随机流。注册后先选 2~4 个方向，服务端用「所选分类下的
 * 代表卡片向量质心」构建冷启动画像，首页立刻变成个性化排序。
 *
 * 【为什么允许跳过】引导不能成为进入网站的墙：跳过同样会标记 onboarded，
 * 之后不再拦截。
 */
export function OnboardingPage({ onFinished }: OnboardingPageProps) {
  const showToast = useToastStore((state) => state.show);
  const { data, isPending, isError, error, refetch } = useQuery({
    queryKey: meKeys.interests(),
    queryFn: fetchInterests,
    staleTime: 60_000,
  });

  const [selected, setSelected] = useState<string[]>([]);
  const [hydrated, setHydrated] = useState(false);
  const [submitting, setSubmitting] = useState<'save' | 'skip' | null>(null);
  const [formError, setFormError] = useState('');

  // 服务端返回上次保存的方向时回填一次（重进页面不丢选择）
  useEffect(() => {
    if (data && !hydrated) {
      setSelected(data.selected ?? []);
      setHydrated(true);
    }
  }, [data, hydrated]);

  const maxTopics = data?.max_topics ?? 6;

  function toggleTopic(key: string) {
    setFormError('');
    setSelected((prev) => {
      if (prev.includes(key)) return prev.filter((k) => k !== key);
      if (prev.length >= maxTopics) {
        setFormError(`最多选择 ${maxTopics} 个方向，先取消一个再选。`);
        return prev;
      }
      return [...prev, key];
    });
  }

  async function submit(topics: string[], mode: 'save' | 'skip') {
    if (submitting) return;
    setSubmitting(mode);
    setFormError('');
    try {
      const result = await saveInterests(topics);
      showToast(result.message);
      onFinished(result.topics);
    } catch (cause) {
      setFormError(cause instanceof ApiError ? cause.message : '保存失败，请稍后重试。');
    } finally {
      setSubmitting(null);
    }
  }

  return (
    <div className={styles.page}>
      <div className={styles.card}>
        <div className={styles.brand}>
          <span className={styles.brandMark}>I</span>
          <span>ILO 技术情报官</span>
        </div>

        <h1 className={styles.title}>先选几个你关心的方向</h1>
        <p className={styles.sub}>
          首页会按你选的方向立刻排序推荐，不必等攒够浏览记录。选 2~4 个最合适。
        </p>

        {isPending && <div className={styles.placeholder}>正在加载可选方向…</div>}

        {isError && (
          <div className={styles.alert} role="alert">
            {error instanceof ApiError ? error.message : '加载失败，请稍后重试。'}
            <button type="button" className={`mini-btn ${styles.retry}`} onClick={() => void refetch()}>
              重试
            </button>
          </div>
        )}

        {data && (
          <>
            <div className={styles.grid} role="group" aria-label="兴趣方向">
              {data.options.map((option) => {
                const active = selected.includes(option.key);
                return (
                  <button
                    key={option.key}
                    type="button"
                    aria-pressed={active}
                    className={`${styles.option} ${active ? styles.optionOn : ''}`}
                    onClick={() => toggleTopic(option.key)}
                    disabled={submitting !== null}
                  >
                    <span className={styles.optionHead}>
                      <span className={styles.optionLabel}>{option.label}</span>
                      <span className={styles.optionCount}>{option.count} 条</span>
                    </span>
                    <span className={styles.optionDesc}>{option.description}</span>
                  </button>
                );
              })}
            </div>

            {formError && (
              <div className={styles.alert} role="alert">
                {formError}
              </div>
            )}

            <div className={styles.actions}>
              <button
                type="button"
                className={`btn btn-primary ${styles.submit}`}
                disabled={submitting !== null || selected.length === 0}
                onClick={() => void submit(selected, 'save')}
              >
                {submitting === 'save'
                  ? '正在生成你的情报流…'
                  : `开始我的情报流${selected.length ? `（已选 ${selected.length}）` : ''}`}
              </button>
              <button
                type="button"
                className={styles.skip}
                disabled={submitting !== null}
                onClick={() => void submit([], 'skip')}
              >
                {submitting === 'skip' ? '跳过中…' : '先跳过，随便看看'}
              </button>
            </div>
            <p className={styles.hint}>
              最多选 {maxTopics} 个方向 · 选得越准，首页推得越对味
            </p>
          </>
        )}
      </div>
    </div>
  );
}
