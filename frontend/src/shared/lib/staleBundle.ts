/**
 * 部署新版后让「已经打开的旧标签页」自己换到新代码。
 *
 * 【为什么需要】手机浏览器常把标签页挂后台保留很久，回到标签页看到的仍是部署前
 * 加载的 JS —— 后端数据/接口修复会即时生效，但前端路由或交互改动看起来「没修好」，
 * 让人误以为改动没生效。页面重新可见时对比线上 index.html 引用的入口脚本 hash，
 * 换了就整页刷新一次（仅生产构建生效）。
 */

const ENTRY_RE = /\/assets\/index-[A-Za-z0-9_-]+\.js/;

/** 当前页面正在运行的入口脚本（Vite 生产构建里 index.html 只有一个入口 index-<hash>.js） */
function currentEntry(): string | null {
  const script = document.querySelector<HTMLScriptElement>(
    'script[type="module"][src*="/assets/index-"]',
  );
  return script?.getAttribute('src')?.match(ENTRY_RE)?.[0] ?? null;
}

/**
 * @param canReload 只有在「可以被打断」的页面状态（如首页且学习抽屉未打开）才刷新，
 *                  避免在阅读/对话中途把用户顶掉。
 */
export function watchForNewBuild(canReload: () => boolean): () => void {
  if (!import.meta.env.PROD) return () => {};

  const current = currentEntry();
  if (!current) return () => {};

  let checking = false;
  let lastCheck = 0;

  const check = async () => {
    if (document.visibilityState !== 'visible' || checking) return;
    const now = Date.now();
    if (now - lastCheck < 60_000) return;
    lastCheck = now;
    checking = true;
    try {
      const res = await fetch('/index.html', { cache: 'no-store' });
      if (!res.ok) return;
      const next = (await res.text()).match(ENTRY_RE)?.[0] ?? null;
      // 拿不到新入口（例如网关返回错误页）就不动，宁可不更新也不刷新空白页
      if (next && next !== current && canReload()) {
        window.location.reload();
      }
    } catch {
      /* 网络不好就下次切回前台再试 */
    } finally {
      checking = false;
    }
  };

  const onVisibility = () => {
    if (document.visibilityState === 'visible') void check();
  };
  const onPageShow = (event: PageTransitionEvent) => {
    if (event.persisted) void check();
  };

  document.addEventListener('visibilitychange', onVisibility);
  window.addEventListener('pageshow', onPageShow);
  return () => {
    document.removeEventListener('visibilitychange', onVisibility);
    window.removeEventListener('pageshow', onPageShow);
  };
}
