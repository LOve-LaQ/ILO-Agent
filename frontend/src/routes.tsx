import { useState } from 'react';
import { Navigate, createBrowserRouter, useNavigate } from 'react-router-dom';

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
  // 学习抽屉是 learning feature 的东西，「我的」页不该知道它存在 ——
  // 组合层负责把 startLearning 接进 LibraryPage 的插槽。
  const { startLearning } = useLearningSession();
  // 抽屉只在用户主动点「继续学习」后才挂载。
  //
  // 不能无条件挂载：抽屉挂载时会尝试恢复上次未完成的会话（restore），成功就自己展开，
  // 而它带一层覆盖整页的半透明遮罩 —— 用户一进「我的」就被压住，连 tab 都点不动。
  // 恢复会话是发现页的事：那边挂载抽屉是必须的，这里不是。
  const [drawerNeeded, setDrawerNeeded] = useState(false);

  return (
    <RequireAuth>
      <LibraryPage
        accountSlot={<AccountMenu />}
        onStartLearning={(card) => {
          setDrawerNeeded(true);
          void startLearning(card);
        }}
      />
      {drawerNeeded && <LearningDrawer />}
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
 * 发现页路由：登录态与角色同样由组合层判断后注入。
 *
 * 为什么不能直接写 `<DiscoveryPage accountSlot={<AccountMenu />} />`：`isAdmin` 要
 * 跟着 auth store 变化（登录/退出/角色调整后立刻生效），静态元素写不出这个响应性。
 * 与 AdminRoute 同一条纪律：discovery 不 import auth，组合层负责传值。
 */
function DiscoveryRoute() {
  const user = useAuthStore((state) => state.user);

  // 新用户（未完成 / 未跳过兴趣引导）先带去选方向：否则首页只能给随机流。
  // 引导页本身可匿名访问会 401，所以这里用已登录态判断。
  if (user && !user.onboarded) {
    return <Navigate to="/onboarding" replace />;
  }

  return (
    <DiscoveryPage
      accountSlot={<AccountMenu />}
      isAdmin={user?.role === 'admin'}
      isAuthenticated={Boolean(user)}
      interestTopics={user?.interest_topics ?? []}
    />
  );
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
      { path: '/', element: <DiscoveryRoute /> },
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
