/**
 * 出网代理自检面板（管理员）
 *
 * 【为什么需要这个按钮】线上采集依赖「容器 → 宿主机代理 → GitHub」这条链路，
 * 代理软件重启后端口会变。端口一旦失效，采集仍然显示「成功」，只是 README
 * 一张都没抓到 —— 故障完全静默。这个面板把「现在到底通不通」变成一个动作。
 *
 * 【为什么一次要展示这么多信息】只给一句「不可用」等于把排查工作原样还回去。
 * 这里同时给出：判定结果、探测的证据（哪个端口、多久、返回什么）、以及可以直接
 * 抄进 .env 的地址 —— 从「发现问题」到「改完重启」应当在同一屏完成。
 */

import { useState } from 'react';

import { useToastStore } from '../../../components/ui/toastStore';
import { ApiError } from '../../../shared/api/client';
import { fmtDateTime } from '../../../shared/lib/format';
import { useProxyHistory, useRunProxyDiagnostic } from '../hooks/useAdmin';
import styles from './ProxyDiagnosticsPanel.module.css';

/** 状态 → 视觉等级。ok 用绿、能救的用橙、救不了的用红 */
function toneOf(status: string): 'ok' | 'warn' | 'bad' {
  if (status === 'ok') return 'ok';
  if (status === 'unreachable') return 'bad';
  return 'warn';
}

function candidateNote(ok: boolean, localOk: boolean | null | undefined): string {
  if (ok) return '容器可用';
  if (localOk) return '仅本机可用';
  return '';
}

export function ProxyDiagnosticsPanel() {
  const run = useRunProxyDiagnostic();
  const history = useProxyHistory();
  const showToast = useToastStore((state) => state.show);
  const [expanded, setExpanded] = useState(false);

  const result = run.data;
  const tone = result ? toneOf(result.status) : 'warn';

  async function handleCopy(url: string) {
    try {
      await navigator.clipboard.writeText(url);
      showToast('地址已复制，粘到项目根 .env 的 ILO_HTTP_PROXY 即可');
    } catch {
      // 非 HTTPS 或浏览器拒绝剪贴板权限时，退化成「手动选中」
      showToast(`复制失败，请手动填写：${url}`);
    }
  }

  const candidates = result?.candidates ?? [];
  const visibleCandidates = expanded ? candidates : candidates.slice(0, 6);
  const hiddenCount = candidates.length - visibleCandidates.length;

  return (
    <div className={styles.panel}>
      <div className={styles.head}>
        <button
          type="button"
          className={`btn btn-primary ${styles.runBtn}`}
          onClick={() => run.mutate()}
          disabled={run.isPending}
        >
          {run.isPending ? '检测中…' : result ? '重新检测' : '开始自检'}
        </button>
        <span className={styles.hint}>
          {run.isPending
            ? '正在探测本机端口，最长约 10 秒 —— 探测器会逐个尝试常见代理端口，请稍等。'
            : '检查「容器 → 宿主机代理 → GitHub」这条链路是否还通。配置正常时约 1 秒出结果。'}
        </span>
      </div>

      {run.isError && (
        <div className={styles.errorBox} role="alert">
          {run.error instanceof ApiError ? run.error.message : '自检请求失败，请稍后重试。'}
        </div>
      )}

      {result && (
        <div className={styles.result} data-tone={tone}>
          <div className={styles.resultHead}>
            <span className={styles.badge} data-tone={tone}>
              {result.status_label}
            </span>
            <span className={styles.meta}>
              {fmtDateTime(result.checked_at)} · 耗时 {(result.elapsed_ms / 1000).toFixed(1)}s ·{' '}
              {result.environment === 'container' ? '容器内探测' : '宿主机探测'}
            </span>
          </div>

          <dl className={styles.facts}>
            <div className={styles.fact}>
              <dt>当前配置</dt>
              <dd>
                {result.configured ?? '未配置'}
                {result.configured && (
                  <small className={styles.source}>（{result.configured_source}）</small>
                )}
              </dd>
            </div>
            <div className={styles.fact}>
              <dt>探测地址</dt>
              <dd>
                {result.probe_host}
                {result.local_host && (
                  <small className={styles.source}>（本机视角另测 {result.local_host}）</small>
                )}
              </dd>
            </div>
          </dl>

          {result.suggested_url && (
            <div className={styles.suggest}>
              <span>建议改成</span>
              <code>{result.suggested_url}</code>
              <button
                type="button"
                className="mini-btn"
                onClick={() => void handleCopy(result.suggested_url as string)}
              >
                复制
              </button>
            </div>
          )}

          {(result.advice?.length ?? 0) > 0 && (
            <ol className={styles.advice}>
              {(result.advice ?? []).map((line) => (
                <li key={line}>{line}</li>
              ))}
            </ol>
          )}

          {candidates.length > 0 && (
            <div className={styles.candidates}>
              <div className={styles.candidatesHead}>
                探测了 {candidates.length} 个端口
                {result.skipped_loopback > 0 &&
                  `（另有 ${result.skipped_loopback} 个只绑回环，容器访问不到）`}
              </div>
              <ul className={styles.candidateList}>
                {visibleCandidates.map((item) => (
                  <li key={item.port} className={styles.candidateRow}>
                    <span className={styles.port}>{item.port}</span>
                    <span
                      className={styles.dot}
                      data-ok={item.ok ? 'true' : 'false'}
                      aria-hidden="true"
                    />
                    <span className={styles.detail}>{item.detail}</span>
                    <span className={styles.elapsed}>{Math.round(item.elapsed_ms)} ms</span>
                    <span className={styles.tags}>
                      {item.current && <em className={styles.tagCurrent}>当前配置</em>}
                      {candidateNote(item.ok, item.local_ok) && (
                        <em className={item.ok ? styles.tagOk : styles.tagWarn}>
                          {candidateNote(item.ok, item.local_ok)}
                        </em>
                      )}
                    </span>
                  </li>
                ))}
              </ul>
              {hiddenCount > 0 && (
                <button
                  type="button"
                  className={styles.moreBtn}
                  onClick={() => setExpanded(true)}
                >
                  展开其余 {hiddenCount} 个
                </button>
              )}
            </div>
          )}
        </div>
      )}

      <div className={styles.history}>
        <div className={styles.candidatesHead}>最近检测</div>
        {history.isPending && <span className={styles.emptyText}>加载中…</span>}
        {history.isError && <span className={styles.emptyText}>历史记录读取失败。</span>}
        {!history.isPending && !history.isError && (history.data?.items.length ?? 0) === 0 && (
          <span className={styles.emptyText}>还没有检测记录。点上面的按钮跑一次。</span>
        )}
        {(history.data?.items.length ?? 0) > 0 && (
          <ul className={styles.historyList}>
            {history.data?.items.map((item) => (
              <li key={`${item.checked_at}-${item.elapsed_ms}`} className={styles.historyRow}>
                <span className={styles.dot} data-ok={item.status === 'ok' ? 'true' : 'false'} />
                <span className={styles.historyStatus}>{item.status_label || item.status}</span>
                <span className={styles.historyMeta}>
                  {fmtDateTime(item.checked_at)} · {(item.elapsed_ms / 1000).toFixed(1)}s
                  {item.suggested_port ? ` · 建议 ${item.suggested_port}` : ''}
                </span>
              </li>
            ))}
          </ul>
        )}
        {history.data?.file && (
          <p className={styles.fileNote}>
            记录文件：<code>{history.data.file}</code>
            （只保留最近 200 次）
          </p>
        )}
      </div>
    </div>
  );
}
