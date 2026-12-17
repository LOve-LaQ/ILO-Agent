import { useEffect } from 'react';
import {
  Navigate,
  Outlet,
  createBrowserRouter,
  useLocation,
  useNavigate,
  useParams,
} from 'react-router-dom';

import { RouteError } from './components/ui/RouteFallback';
import { AccountDeletePage } from './features/auth/components/AccountDeletePage';
import { AdminPage } from './features/admin/AdminPage';
import { ProxyDiagnosticsPanel } from './features/admin/components/ProxyDiagnosticsPanel';
import { useAuthStore } from './features/auth/store';
import { AccountMenu } from './features/auth/components/AccountMenu';
import { AccountSecurityPage } from './features/auth/components/AccountSecurityPage';
import { ForgotPasswordPage } from './features/auth/components/ForgotPasswordPage';
import { LoginPage } from './features/auth/components/LoginPage';
import { RegisterPage } from './features/auth/components/RegisterPage';
import { RequireAuth } from './features/auth/components/RequireAuth';
import { ResetPasswordPage } from './features/auth/components/ResetPasswordPage';
import { VerifyEmailPage } from './features/auth/components/VerifyEmailPage';
import { DiscoveryPage } from './features/discovery/DiscoveryPage';
import { PrivacyPage, TermsPage } from './features/legal/LegalPages';
import { LibraryPage } from './features/library/LibraryPage';
import { LearningDrawer } from './features/learning/components/LearningDrawer';
import { useLearningSession } from './features/learning/hooks/useLearningSession';
import { OnboardingPage } from './features/onboarding/OnboardingPage';
import { queryClient } from './shared/api/queryClient';
import type { TechCard } from './shared/types/card';

/**
 * 路由表 —— 同时也是**组合层**。
 *
 * 【模块边界】features 之间不互相 import，跨 feature 的组合都写在这里：
 * - 账号区域（auth）以插槽形式注入发现页与「我的」页的顶栏；
 * - 「我的」页只声明 `onStartLearning` 插槽，具体由这里接到 learning 的学习抽屉上。
 *
 * 权限边界：
 * - `/discover/*` 匿名可读，首页无需登录
 * - `/learning/*` 必须登录：后端强制校验 access token，前端在未登录时点「开始讲解」
 *   会拿到 401，客户端随即引导到 `/login?redirect=原地址`
 * - `/library` 用 <RequireAuth> 包一层：真正的边界在后端（`/me/*` 一律校验 token 且
 *   只返回 current_user 自己的数据），这里只负责别让用户点进去才吃 401
 */
function LibraryRoute() {
  // 学习页是独立路由（见 LearningRoute）：「我的」页只负责把点击转成导航，
  // 不关心学习抽屉怎么实现。
  const navigate = useNavigate();

  return (
    <RequireAuth>
      <LibraryPage
        accountSlot={<AccountMenu />}
        onStartLearning={(card) => {
          navigate(`/cards/${encodeURIComponent(card.id)}`, { state: { card } });
        }}
      />
    </RequireAuth>
  );
}

/**
 * 管理后台路由：登录态与角色由组合层判断后以 props 注入。
 *
 * 【为什么不在 AdminPage 里读 auth store】features 之间零交叉依赖：
 * admin 不该 import auth。组合根已经依赖 auth，由它把 role 传下去最自然。
 * 这里隐藏入口只是体验优化 —— 真正的边界在后端 require_admin（403）。
 */
function AdminRoute() {
  const user = useAuthStore((state) => state.user);

  return (
    <RequireAuth>
      <AdminPage
        accountSlot={<AccountMenu />}
        isAdmin={user?.role === 'admin'}
        currentUserId={user?.id}
      />
    </RequireAuth>
  );
}

/**
 * 发现页布局路由：`/` 与 `/cards/:cardId` 共用同一个组件实例。
 *
 * 【为什么学习页要做成子路由而不是纯弹窗】
 * 1. 手机返回键遵循浏览器历史：/cards/x → 返回 → /，不会直接退出站点；
 * 2. 父布局保持挂载，返回首页时卡片流不重挂载、滚动位置还在；
 * 3. 刷新或分享 `/cards/x` 也能直接打开同一张卡（LearningRoute 按 id 回查）。
 *
 * 抽屉（LearningDrawer）常驻在布局里，才能保留「刷新后自动恢复未完成会话」的行为；
 * 路由型抽屉打开时由子路由 LearningRoute 驱动，关闭时由它清理。
 */
function DiscoveryLayout() {
  const user = useAuthStore((state) => state.user);

  // 新用户（未完成 / 未跳过兴趣引导）先带去选方向：否则首页只能给随机流。
  // 引导页本身可匿名访问会 401，所以这里用已登录态判断。
  if (user && !user.onboarded) {
    return <Navigate to="/onboarding" replace />;
  }

  return (
    <>
      <DiscoveryPage
        accountSlot={<AccountMenu />}
        isAdmin={user?.role === 'admin'}
        isAuthenticated={Boolean(user)}
        interestTopics={user?.interest_topics ?? []}
      />
      <Outlet />
      <LearningDrawer />
    </>
  );
}

/**
 * 学习页路由 `/cards/:cardId`：把 URL 里的卡片 id 装载进学习抽屉。
 *
 * 点击列表卡片时导航 state 里带着完整卡片对象（省一次请求）；刷新 / 直接打开
 * 分享链接时 state 为空，交给 openCardById 回查 `/discover/cards/{id}`。
 * 离开路由（返回键 / 关闭按钮）时关闭抽屉状态，保持「路由即开关」。
 */
function LearningRoute() {
  const { cardId = '' } = useParams();
  const location = useLocation();
  const { openCardById, close } = useLearningSession();
  const cardFromState = (location.state as { card?: TechCard } | null)?.card ?? null;

  useEffect(() => {
    void openCardById(cardId, cardFromState);
    return () => {
      close();
    };
    // cardFromState 只作为本次装载的初始值，不应因引用变化重置正在读的内容
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [cardId, openCardById, close]);

  return null;
}

/**
 * 兴趣引导路由：组合层负责把「保存成功」接回 auth store 与首页跳转。
 * onboarding 自身不 import auth（features 之间零交叉依赖），只通过 onFinished 回调
 * 把最终选择交回组合层。
 */
function OnboardingRoute() {
  const navigate = useNavigate();
  const user = useAuthStore((state) => state.user);
  const setUser = useAuthStore((state) => state.setUser);

  return (
    <RequireAuth>
      <OnboardingPage
        onFinished={(topics) => {
          if (user) {
            setUser({ ...user, onboarded: true, interest_topics: topics });
          }
          // 首页推荐依赖画像：清掉缓存，回到首页时按新画像重新拉取
          void queryClient.invalidateQueries();
          navigate('/', { replace: true });
        }}
      />
    </RequireAuth>
  );
}

/**
 * 账号安全路由。
 *
 * 【环境自检为什么插在这里】它诊断的是「采集链路」而不是账号本身，但对管理员
 * 来说「这台机器现在健康吗」和账号安全是同一类问题，都归在「我需要确认一切正常」
 * 这一个心智下。更重要的是：这个页面已经有登录态与角色上下文，不必再造一个入口。
 *
 * 是否注入面板由这里判断（与 AdminRoute 同一条纪律：auth 不认识 admin）。
 */
function AccountSecurityRoute() {
  const user = useAuthStore((state) => state.user);

  return (
    <RequireAuth>
      <AccountSecurityPage
        adminSlot={user?.role === 'admin' ? <ProxyDiagnosticsPanel /> : undefined}
      />
    </RequireAuth>
  );
}

export const router = createBrowserRouter([
  {
    // pathless layout route：只为挂 errorElement，不改变任何子路由的 URL。
    // 未匹配路由（404）与任意子路由渲染异常都落到这里；没有它，React Router 会把
    // 给开发者看的 "Hey developer 👋" 提示直接渲染给用户。
    errorElement: <RouteError />,
    children: [
      {
        path: '/',
        element: <DiscoveryLayout />,
        children: [
          { index: true },
          // 学习页：独立 URL，手机返回键回到首页；刷新/分享也能打开同一张卡
          { path: 'cards/:cardId', element: <LearningRoute /> },
        ],
      },
      { path: '/library', element: <LibraryRoute /> },
      { path: '/admin', element: <AdminRoute /> },
      { path: '/login', element: <LoginPage /> },
      { path: '/register', element: <RegisterPage /> },
      // 兴趣引导：仅登录后可达；注册 -> 验证邮箱 -> 登录后被带到此处
      { path: '/onboarding', element: <OnboardingRoute /> },
      { path: '/forgot-password', element: <ForgotPasswordPage /> },
      { path: '/reset-password', element: <ResetPasswordPage /> },
      // 确认邮件链接落地页：可匿名访问（用户很可能在别的设备/未登录状态下点开邮件）
      { path: '/verify-email', element: <VerifyEmailPage /> },
      {
        // 账号安全（设备管理 / 改密 / 导出）必须登录：真正的边界在后端 /auth/* 与 /me/*
        path: '/account/security',
        element: <AccountSecurityRoute />,
      },
      // 注销页可匿名访问：冷静期内账号已停用、无法登录，撤销注销需在此页用「标识 + 密码」自证
      { path: '/account/delete', element: <AccountDeletePage /> },
      { path: '/legal/privacy', element: <PrivacyPage /> },
      { path: '/legal/terms', element: <TermsPage /> },
    ],
  },
]);
