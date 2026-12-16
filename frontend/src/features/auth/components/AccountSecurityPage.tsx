import { useQueryClient } from '@tanstack/react-query';
import { useCallback, useMemo, useState, type FormEvent, type ReactNode } from 'react';
import { Link } from 'react-router-dom';

import { useToastStore } from '../../../components/ui/toastStore';
import { ApiError } from '../../../shared/api/client';
import { fetchMyExport } from '../../../shared/api/me';
import { downloadJsonFile } from '../../../shared/lib/download';
import { fmtDateTime, fmtRelative } from '../../../shared/lib/format';
import { changePassword, resendVerificationEmail } from '../api';
import {
  SESSIONS_KEY,
  useAuthSessions,
  useRevokeOtherSessions,
  useRevokeSession,
} from '../hooks/useAuthSessions';
import { useCaptchaConfig } from '../hooks/useCaptchaConfig';
import { useAuthStore } from '../store';
import { checkPassword, passwordStrength } from '../validation';
import { CaptchaChallenge, type CaptchaResult } from './CaptchaChallenge';
import styles from './Auth.module.css';

function isCaptchaError(code: string | undefined): boolean {
  return (
    code === 'CAPTCHA_REQUIRED' || code === 'CAPTCHA_FAILED' || code === 'CAPTCHA_MISCONFIGURED'
  );
}

/**
 * 账号安全页（需登录）：登录设备管理 + 修改密码 + 数据导出 + 注销入口。
 *
 * 【为什么把设备管理放这里】改密会撤销「除当前设备外」的全部会话（后端行为），
 * 用户需要一个地方看到「现在有哪些设备在登录」，否则改密后「其他设备被下线」是不可见的。
 *
 * 【adminSlot 为什么是插槽而不是 import】环境自检属于 admin feature。features
 * 之间零交叉依赖，这里只负责在页面里留一个位置；是否注入、注入什么由组合层
 * （routes.tsx）按当前用户角色决定 —— 页面本身不知道也不会去判断「谁是管理员」。
 */
interface AccountSecurityPageProps {
  adminSlot?: ReactNode;
}

export function AccountSecurityPage({ adminSlot }: AccountSecurityPageProps) {
  const user = useAuthStore((state) => state.user);
  const showToast = useToastStore((state) => state.show);
  const queryClient = useQueryClient();

  const sessions = useAuthSessions();
  const revokeOne = useRevokeSession();
  const revokeOthers = useRevokeOtherSessions();

  // ===== 修改密码 =====
  const [currentPassword, setCurrentPassword] = useState('');
  const [newPassword, setNewPassword] = useState('');
  const [confirm, setConfirm] = useState('');
  const [pwError, setPwError] = useState('');
  const [pwDone, setPwDone] = useState('');
  const [pwSubmitting, setPwSubmitting] = useState(false);

  const captcha = useCaptchaConfig();
  const captchaRequired = captcha.data?.enabled === true;
  const [captchaResult, setCaptchaResult] = useState<CaptchaResult | null>(null);
  const [captchaBlocked, setCaptchaBlocked] = useState(false);
  const [captchaReset, setCaptchaReset] = useState(0);

  const newPasswordError = useMemo(
    () =>
      newPassword
        ? checkPassword(newPassword, { username: user?.username, email: user?.email }) ?? ''
        : '',
    [newPassword, user?.username, user?.email],
  );
  const strength = useMemo(() => passwordStrength(newPassword), [newPassword]);

  const handleCaptchaVerify = useCallback(
    (result: CaptchaResult | null) => setCaptchaResult(result),
    [],
  );
  const handleCaptchaUnavailable = useCallback(
    (unavailable: boolean) => setCaptchaBlocked(unavailable),
    [],
  );
  const captchaIncomplete = captchaRequired && (captchaBlocked || !captchaResult);

  async function handleChangePassword(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (pwSubmitting) return;

    if (!currentPassword || !newPassword) {
      setPwError('请填写当前密码与新密码。');
      return;
    }
    const reason = checkPassword(newPassword, { username: user?.username, email: user?.email });
    if (reason) {
      setPwError(reason);
      return;
    }
    if (confirm !== newPassword) {
      setPwError('两次输入的新密码不一致。');
      return;
    }

    setPwSubmitting(true);
    setPwError('');
    setPwDone('');
    try {
      const data = await changePassword({
        current_password: currentPassword,
        new_password: newPassword,
        captcha_token: captchaRequired ? (captchaResult?.token ?? null) : null,
        captcha_knock: captchaRequired ? (captchaResult?.knock ?? null) : null,
        captcha_dfu: captchaRequired ? (captchaResult?.dfu ?? null) : null,
        captcha_ip: captchaRequired ? (captchaResult?.ip ?? null) : null,
      });
      setPwDone(data.message);
      setCurrentPassword('');
      setNewPassword('');
      setConfirm('');
      setCaptchaReset((value) => value + 1);
      // 改密会撤销「其他设备」的会话，让设备列表立刻反映这次下线
      void queryClient.invalidateQueries({ queryKey: SESSIONS_KEY });
      showToast('密码已修改');
    } catch (cause) {
      if (cause instanceof ApiError) {
        if (isCaptchaError(cause.code)) setCaptchaReset((value) => value + 1);
        setPwError(cause.message);
      } else {
        setPwError('修改失败，请稍后重试。');
      }
    } finally {
      setPwSubmitting(false);
    }
  }

  // ===== 数据导出 =====
  const [exporting, setExporting] = useState(false);

  async function handleExport() {
    if (exporting) return;
    setExporting(true);
    try {
      const data = await fetchMyExport();
      downloadJsonFile(data, `ilo-export-${user?.username ?? 'me'}.json`);
      showToast('数据已导出');
    } catch (cause) {
      showToast(cause instanceof ApiError ? cause.message : '导出失败，请稍后重试');
    } finally {
      setExporting(false);
    }
  }

  // ===== 邮箱验证 =====
  // 未验证账号已无法登录，理论上这里只会在历史会话里出现「未验证」状态；
  // 保留重发入口作为兜底（接口按邮箱限流，匿名/登录态都可调用）。
  const [resending, setResending] = useState(false);

  async function handleResendVerification() {
    if (resending || !user) return;
    setResending(true);
    try {
      const data = await resendVerificationEmail(user.email);
      showToast(data.message);
    } catch (cause) {
      showToast(cause instanceof ApiError ? cause.message : '发送失败，请稍后重试');
    } finally {
      setResending(false);
    }
  }

  const sessionItems = sessions.data?.items ?? [];

  return (
    <div className={styles.page}>
      <div className={`${styles.card} ${styles.wideCard}`}>
        <div className={styles.brand}>
          <span className={styles.brandMark}>I</span>
          <span>账号安全</span>
        </div>

        {/* ============ 登录设备 ============ */}
        <h2 className={styles.title}>登录设备</h2>
        <p className={styles.sub}>改密或下线其他设备后，对应设备上的登录会立即失效。</p>

        <div className={styles.infoList}>
          {sessions.isPending && <span className={styles.muted}>加载中…</span>}
          {sessions.isError && <span className={styles.fieldError}>设备列表加载失败。</span>}
          {sessionItems.map((item) => (
            <div key={item.id} className={styles.infoRow}>
              <span>
                {item.user_agent ? item.user_agent.slice(0, 48) : '未知设备'}
                {item.current && <strong>（当前设备）</strong>}
                <br />
                <small>
                  最近活跃 {fmtRelative(item.last_seen_at)} · 创建于 {fmtDateTime(item.created_at)}
                </small>
              </span>
              {!item.current && (
                <button
                  type="button"
                  className="mini-btn"
                  onClick={() => revokeOne.mutate(item.id)}
                  disabled={revokeOne.isPending}
                >
                  下线
                </button>
              )}
            </div>
          ))}
          {!sessions.isPending && !sessions.isError && sessionItems.length === 0 && (
            <span className={styles.muted}>没有其他登录设备。</span>
          )}
        </div>

        {sessionItems.length > 1 && (
          <div className={styles.inlineActions}>
            <button
              type="button"
              className="mini-btn"
              onClick={() => revokeOthers.mutate()}
              disabled={revokeOthers.isPending}
            >
              下线其他所有设备
            </button>
          </div>
        )}

        {/* ============ 修改密码 ============ */}
        <h2 className={styles.title} style={{ marginTop: 26 }}>
          修改密码
        </h2>
        <p className={styles.sub}>修改后，除当前设备外的其他设备会被立即下线。</p>

        <form className={styles.form} onSubmit={handleChangePassword} noValidate>
          {pwError && (
            <div className={styles.alert} role="alert">
              {pwError}
            </div>
          )}
          {pwDone && (
            <div className={styles.notice} role="status">
              {pwDone}
            </div>
          )}

          <div className={styles.field}>
            <label className={styles.label} htmlFor="current-password">
              当前密码
            </label>
            <input
              id="current-password"
              className={styles.input}
              type="password"
              autoComplete="current-password"
              value={currentPassword}
              onChange={(event) => setCurrentPassword(event.target.value)}
              disabled={pwSubmitting}
            />
          </div>

          <div className={styles.field}>
            <label className={styles.label} htmlFor="new-password">
              新密码
            </label>
            <input
              id="new-password"
              className={styles.input}
              type="password"
              autoComplete="new-password"
              aria-invalid={newPasswordError ? 'true' : 'false'}
              value={newPassword}
              onChange={(event) => setNewPassword(event.target.value)}
              disabled={pwSubmitting}
            />
            {newPassword && (
              <div className={styles.strength} aria-hidden="true">
                <div className={styles.strengthBar}>
                  <div
                    className={styles.strengthFill}
                    data-score={strength.score}
                    style={{ width: `${(strength.score > 0 ? strength.score : 0.4) * 25}%` }}
                  />
                </div>
                <span className={styles.strengthLabel}>{strength.label}</span>
              </div>
            )}
            {newPasswordError && <span className={styles.fieldError}>{newPasswordError}</span>}
          </div>

          <div className={styles.field}>
            <label className={styles.label} htmlFor="confirm-new-password">
              确认新密码
            </label>
            <input
              id="confirm-new-password"
              className={styles.input}
              type="password"
              autoComplete="new-password"
              value={confirm}
              onChange={(event) => setConfirm(event.target.value)}
              disabled={pwSubmitting}
            />
          </div>

          {captchaRequired && (
            <CaptchaChallenge
              vid={captcha.data?.vid ?? ''}
              onVerify={handleCaptchaVerify}
              onUnavailable={handleCaptchaUnavailable}
              resetSignal={captchaReset}
            />
          )}

          <button
            className={`btn btn-primary ${styles.submit}`}
            type="submit"
            disabled={pwSubmitting || captchaIncomplete}
          >
            {pwSubmitting ? '提交中…' : '修改密码'}
          </button>
        </form>

        {/* ============ 邮箱验证 ============ */}
        {/* 注册后必须先确认邮箱才能登录，正常登录进来的账号这里都应是「已验证」 */}
        <h2 className={styles.title} style={{ marginTop: 26 }}>
          邮箱验证
        </h2>
        <p className={styles.sub}>
          {user?.email_verified
            ? '这个邮箱已确认可以正常收信。'
            : '这个邮箱尚未验证（旧会话形态），验证后才能在其它设备登录。'}
        </p>
        {user && !user.email_verified && (
          <div className={styles.inlineActions}>
            <button
              type="button"
              className="mini-btn"
              onClick={() => void handleResendVerification()}
              disabled={resending}
            >
              {resending ? '发送中…' : '重新发送确认邮件'}
            </button>
          </div>
        )}

        {/* ============ 环境自检（管理员，由组合层注入） ============ */}
        {adminSlot && (
          <>
            <h2 className={styles.title} style={{ marginTop: 26 }}>
              环境自检
            </h2>
            <p className={styles.sub}>
              线上采集依赖「容器 → 宿主机代理 → GitHub」。代理端口失效时采集仍显示成功，
              只是抓不到正文 —— 这里可以直接验证这条链路还通不通。
            </p>
            {adminSlot}
          </>
        )}

        {/* ============ 数据与账号 ============ */}
        <h2 className={styles.title} style={{ marginTop: 26 }}>
          数据与账号
        </h2>
        <p className={styles.sub}>你可以随时导出自己的全部数据，或申请注销账号。</p>
        <div className={styles.inlineActions}>
          <button
            type="button"
            className="mini-btn"
            onClick={() => void handleExport()}
            disabled={exporting}
          >
            {exporting ? '导出中…' : '导出我的数据（JSON）'}
          </button>
          <Link className="mini-btn" to="/account/delete">
            注销账号
          </Link>
        </div>

        <p className={styles.quietFoot}>
          <Link to="/">← 返回首页</Link>
        </p>
      </div>
    </div>
  );
}
