import { api } from '../../shared/api/client';
import type { components } from '../../shared/api/schema';

/**
 * 管理后台接口。
 *
 * 【契约边界】类型全部由后端 OpenAPI 派生，勿手写字段。
 * 权威定义见 backend/src/schemas/admin.py，改动后端后执行 `npm run gen:api`。
 */

export type FeatureFlagItem = components['schemas']['FeatureFlagItem'];
export type FeatureFlagListResponse = components['schemas']['FeatureFlagListResponse'];
export type AdminUserItem = components['schemas']['AdminUserItem'];
export type AdminUserListResponse = components['schemas']['AdminUserListResponse'];
export type SimpleMessageResponse = components['schemas']['SimpleMessageResponse'];
export type LlmUsageResponse = components['schemas']['LlmUsageResponse'];
export type DailyCostPoint = components['schemas']['DailyCostPoint'];
export type PurposeCostItem = components['schemas']['PurposeCostItem'];
export type CostForecast = components['schemas']['CostForecast'];
export type ProxyDiagnosticResult = components['schemas']['ProxyDiagnosticResponse'];
export type ProxyCandidate = components['schemas']['ProxyCandidate'];
export type ProxyHistoryItem = components['schemas']['ProxyHistoryItem'];
export type ProxyHistoryListResponse = components['schemas']['ProxyHistoryListResponse'];
export type AdminCardItem = components['schemas']['AdminCardItem'];
export type AdminCardListResponse = components['schemas']['AdminCardListResponse'];
export type AdminCardUpdateRequest = components['schemas']['AdminCardUpdateRequest'];

export const adminKeys = {
  all: ['admin'] as const,
  features: () => ['admin', 'features'] as const,
  users: (search: string) => ['admin', 'users', search] as const,
  cards: (search: string) => ['admin', 'cards', search] as const,
  llmUsage: (days: number) => ['admin', 'llm-usage', days] as const,
  proxyHistory: () => ['admin', 'proxy-history'] as const,
};

/** GET /admin/features —— 全部功能开关（含代码默认值） */
export function fetchFeatureFlags(): Promise<FeatureFlagListResponse> {
  return api.get<FeatureFlagListResponse>('/admin/features');
}

/** PATCH /admin/features/{key} —— 开关某个模块，立即生效 */
export function updateFeatureFlag(key: string, enabled: boolean): Promise<FeatureFlagItem> {
  return api.patch<FeatureFlagItem>(`/admin/features/${encodeURIComponent(key)}`, { enabled });
}

/** GET /admin/users —— 用户列表（邮箱 / 用户名模糊搜索） */
export function fetchAdminUsers(search: string): Promise<AdminUserListResponse> {
  const query = search.trim() ? `?search=${encodeURIComponent(search.trim())}` : '';
  return api.get<AdminUserListResponse>(`/admin/users${query}`);
}

/** PATCH /admin/users/{id}/role —— 调整角色 */
export function updateUserRole(userId: string, role: string): Promise<AdminUserItem> {
  return api.patch<AdminUserItem>(`/admin/users/${encodeURIComponent(userId)}/role`, { role });
}

/** DELETE /admin/users/{id} —— 删除账号（立即清除个人数据并匿名化，不可恢复） */
export function deleteAdminUser(userId: string): Promise<SimpleMessageResponse> {
  return api.delete<SimpleMessageResponse>(`/admin/users/${encodeURIComponent(userId)}`);
}

/** GET /admin/cards —— 卡片列表（含已下架；按标题 / 摘要 / id 搜索） */
export function fetchAdminCards(search: string): Promise<AdminCardListResponse> {
  const params = new URLSearchParams({ limit: '30' });
  if (search.trim()) params.set('search', search.trim());
  return api.get<AdminCardListResponse>(`/admin/cards?${params.toString()}`);
}

/** PATCH /admin/cards/{id} —— 下架 / 置顶 / 手动改写摘要（只改传了的字段） */
export function updateAdminCard(
  itemId: string,
  patch: AdminCardUpdateRequest,
): Promise<AdminCardItem> {
  return api.patch<AdminCardItem>(`/admin/cards/${encodeURIComponent(itemId)}`, patch);
}

/**
 * GET /admin/llm/usage —— 成本面板
 *
 * 预测值一律由后端给（`forecast`），前端**不做二次计算**：两边各算一遍必然出现
 * 「面板说 12 元、账单说 9 元」这种谁也解释不清的差异。
 */
export function fetchLlmUsage(days: number): Promise<LlmUsageResponse> {
  return api.get<LlmUsageResponse>(`/admin/llm/usage?days=${days}`);
}

/**
 * POST /admin/diagnostics/proxy —— 立刻跑一次出网代理自检
 *
 * 用 POST 是因为它有副作用（写历史、落日志）且结果随时间变化：一个「看起来
 * 只是查询」的接口被浏览器或中间层缓存，是运维面板最经典的故障来源。
 */
export function runProxyDiagnostic(): Promise<ProxyDiagnosticResult> {
  return api.post<ProxyDiagnosticResult>('/admin/diagnostics/proxy');
}

/** GET /admin/diagnostics/proxy/history —— 最近几次自检（最新在前） */
export function fetchProxyHistory(limit = 10): Promise<ProxyHistoryListResponse> {
  return api.get<ProxyHistoryListResponse>(`/admin/diagnostics/proxy/history?limit=${limit}`);
}
