import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';

import { useToastStore } from '../../../components/ui/toastStore';
import { useAccessToken } from '../../../shared/api/authToken';
import { ApiError } from '../../../shared/api/client';
import {
  createBookmarkFolder,
  deleteBookmarkFolder,
  fetchBookmarkFolders,
  meKeys,
  renameBookmarkFolder,
  updateBookmark,
  type BookmarkUpdateRequest,
} from '../../../shared/api/me';

/** 把收藏整理接口的错误翻成一句提示 */
function errorText(error: unknown): string {
  if (error instanceof ApiError) return error.message;
  return '操作失败，请稍后重试。';
}

/** 收藏分类列表（含每类数量与未分类数量）；未登录不发请求 */
export function useBookmarkFolders() {
  const token = useAccessToken();
  return useQuery({
    queryKey: meKeys.bookmarkFolders(),
    queryFn: fetchBookmarkFolders,
    enabled: token !== null,
    staleTime: 30_000,
  });
}

/** 修改一条收藏的分类 / 备注 / 待看已读状态 */
export function useUpdateBookmark() {
  const queryClient = useQueryClient();
  const showToast = useToastStore((state) => state.show);

  return useMutation({
    mutationFn: ({ itemId, patch }: { itemId: string; patch: BookmarkUpdateRequest }) =>
      updateBookmark(itemId, patch),
    onSuccess: (data, variables) => {
      void queryClient.invalidateQueries({ queryKey: meKeys.all });
      // 只在有明显动作时给提示：备注每次失焦都弹会很吵，由调用方自己决定是否提示
      if (variables.patch.status) {
        showToast(data.status === 'read' ? '已标记为已读' : '已标记为待看');
      } else if (variables.patch.folder_id !== undefined) {
        showToast(data.folder_name ? `已移到分类「${data.folder_name}」` : '已移回未分类');
      }
    },
    onError: (error) => showToast(errorText(error)),
  });
}

/** 新建收藏分类 */
export function useCreateBookmarkFolder() {
  const queryClient = useQueryClient();
  const showToast = useToastStore((state) => state.show);

  return useMutation({
    mutationFn: (name: string) => createBookmarkFolder(name),
    onSuccess: (folder) => {
      void queryClient.invalidateQueries({ queryKey: meKeys.all });
      showToast(`已创建分类「${folder.name}」`);
    },
    onError: (error) => showToast(errorText(error)),
  });
}

/** 重命名收藏分类 */
export function useRenameBookmarkFolder() {
  const queryClient = useQueryClient();
  const showToast = useToastStore((state) => state.show);

  return useMutation({
    mutationFn: ({ folderId, name }: { folderId: string; name: string }) =>
      renameBookmarkFolder(folderId, name),
    onSuccess: (folder) => {
      void queryClient.invalidateQueries({ queryKey: meKeys.all });
      showToast(`分类已重命名为「${folder.name}」`);
    },
    onError: (error) => showToast(errorText(error)),
  });
}

/** 删除收藏分类（其下收藏移回未分类） */
export function useDeleteBookmarkFolder() {
  const queryClient = useQueryClient();
  const showToast = useToastStore((state) => state.show);

  return useMutation({
    mutationFn: (folderId: string) => deleteBookmarkFolder(folderId),
    onSuccess: (data) => {
      void queryClient.invalidateQueries({ queryKey: meKeys.all });
      showToast(data.message);
    },
    onError: (error) => showToast(errorText(error)),
  });
}
