import clsx from 'clsx';
import { useState } from 'react';

import { useToastStore } from '../../../components/ui/toastStore';
import type { BookmarkItem } from '../../../shared/api/me';
import { useBookmarkToggle } from '../../../shared/hooks/useBookmarks';
import { cardText, catLabel, fmtRelative } from '../../../shared/lib/format';
import type { TechCard } from '../../../shared/types/card';
import {
  useBookmarkFolders,
  useCreateBookmarkFolder,
  useDeleteBookmarkFolder,
  useRenameBookmarkFolder,
  useUpdateBookmark,
} from '../hooks/useBookmarkFolders';
import { useProvenance } from '../hooks/useProvenance';
import styles from '../LibraryPage.module.css';
import { ProvenancePanel } from './ProvenancePanel';

interface BookmarkListProps {
  items: BookmarkItem[];
  /** 由组合根注入：learning 是另一个 feature，library 不得 import 它 */
  onStartLearning?: (card: TechCard) => void;
}

/** 分类筛选的伪 id：全部 / 未分类 */
const ALL_FOLDERS = 'all';
const UNCATEGORIZED = 'uncategorized';

/**
 * 收藏列表（含收藏整理能力）。
 *
 * 每条收藏的卡片快照来自服务端（`BookmarkItem.card`），但**可能是 null** —— 卡片被
 * 清理或知识库不可用时，收藏本身不该消失。这时照常列出这条收藏并说明原因，
 * 而不是把它藏起来假装不存在。
 *
 * 整理能力：
 * - 自定义分类（单分类；删除分类只把收藏移回未分类，不删收藏）；
 * - 收藏备注；待看 / 已读状态。
 *
 * 列表按分类在**前端过滤**：收藏 id 集合还需要供发现页渲染收藏态，共用同一份缓存；
 * 若改成按分类分别请求，切换分类就要多一次往返，且缓存键会变复杂。
 *
 * 溯源面板按需展开：默认折叠，展开哪一条才查哪一条，不做 N 次预取。
 */
export function BookmarkList({ items, onStartLearning }: BookmarkListProps) {
  const [expandedId, setExpandedId] = useState<string | null>(null);
  const { toggle, pending } = useBookmarkToggle();
  const provenance = useProvenance(expandedId);
  const showToast = useToastStore((state) => state.show);

  const foldersQuery = useBookmarkFolders();
  const updateBookmark = useUpdateBookmark();
  const createFolder = useCreateBookmarkFolder();
  const renameFolder = useRenameBookmarkFolder();
  const deleteFolder = useDeleteBookmarkFolder();

  const folderItems = foldersQuery.data?.items ?? [];
  const [activeFolder, setActiveFolder] = useState<string>(ALL_FOLDERS);
  const [creatingFolder, setCreatingFolder] = useState(false);
  const [newFolderName, setNewFolderName] = useState('');
  const [renamingFolder, setRenamingFolder] = useState(false);
  const [renameDraft, setRenameDraft] = useState('');
  const [confirmingDelete, setConfirmingDelete] = useState(false);
  const [editingNoteId, setEditingNoteId] = useState<string | null>(null);
  const [noteDraft, setNoteDraft] = useState('');

  // 分类被删掉 / 切换时，若当前选中项已不存在，回退到「全部」
  const activeFolderValid =
    activeFolder === ALL_FOLDERS ||
    activeFolder === UNCATEGORIZED ||
    folderItems.some((folder) => folder.id === activeFolder);
  const effectiveFolder = activeFolderValid ? activeFolder : ALL_FOLDERS;
  const activeFolderObj = folderItems.find((folder) => folder.id === effectiveFolder);

  const totalBookmarks = foldersQuery.data?.total_bookmarks ?? items.length;
  const uncategorizedCount =
    foldersQuery.data?.uncategorized_count ??
    items.filter((item) => !item.folder_id).length;

  const visibleItems = items.filter((item) => {
    if (effectiveFolder === ALL_FOLDERS) return true;
    if (effectiveFolder === UNCATEGORIZED) return !item.folder_id;
    return item.folder_id === effectiveFolder;
  });

  function selectFolder(value: string) {
    setActiveFolder(value);
    setRenamingFolder(false);
    setConfirmingDelete(false);
  }

  function handleCreateFolder() {
    const name = newFolderName.trim();
    if (!name || createFolder.isPending) return;
    createFolder.mutate(name, {
      onSuccess: () => {
        setCreatingFolder(false);
        setNewFolderName('');
      },
    });
  }

  function startRenameFolder() {
    if (!activeFolderObj) return;
    setRenameDraft(activeFolderObj.name);
    setRenamingFolder(true);
    setConfirmingDelete(false);
  }

  function handleRenameFolder() {
    if (!activeFolderObj) return;
    const name = renameDraft.trim();
    if (!name || renameFolder.isPending) return;
    renameFolder.mutate(
      { folderId: activeFolderObj.id, name },
      { onSuccess: () => setRenamingFolder(false) },
    );
  }

  function handleDeleteFolder() {
    if (!activeFolderObj || deleteFolder.isPending) return;
    deleteFolder.mutate(activeFolderObj.id, {
      onSuccess: () => {
        setConfirmingDelete(false);
        selectFolder(ALL_FOLDERS);
      },
    });
  }

  function startEditNote(item: BookmarkItem) {
    setEditingNoteId(item.item_id);
    setNoteDraft(item.note ?? '');
  }

  function saveNote(itemId: string) {
    updateBookmark.mutate(
      { itemId, patch: { note: noteDraft } },
      {
        onSuccess: () => {
          setEditingNoteId(null);
          showToast('备注已保存');
        },
      },
    );
  }

  return (
    <div className={styles.bookmarkWrap}>
      <div className={styles.folderBar} role="tablist" aria-label="收藏分类">
        <button
          type="button"
          role="tab"
          aria-selected={effectiveFolder === ALL_FOLDERS}
          className={clsx(styles.folderChip, effectiveFolder === ALL_FOLDERS && styles.folderChipOn)}
          onClick={() => selectFolder(ALL_FOLDERS)}
        >
          全部
          <span className={styles.folderCount}>{totalBookmarks}</span>
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={effectiveFolder === UNCATEGORIZED}
          className={clsx(
            styles.folderChip,
            effectiveFolder === UNCATEGORIZED && styles.folderChipOn,
          )}
          onClick={() => selectFolder(UNCATEGORIZED)}
        >
          未分类
          <span className={styles.folderCount}>{uncategorizedCount}</span>
        </button>
        {folderItems.map((folder) => (
          <button
            key={folder.id}
            type="button"
            role="tab"
            aria-selected={effectiveFolder === folder.id}
            className={clsx(
              styles.folderChip,
              effectiveFolder === folder.id && styles.folderChipOn,
            )}
            onClick={() => selectFolder(folder.id)}
          >
            📁 {folder.name}
            <span className={styles.folderCount}>{folder.count}</span>
          </button>
        ))}

        {creatingFolder ? (
          <span className={styles.folderCreate}>
            <input
              autoFocus
              className={styles.folderInput}
              value={newFolderName}
              maxLength={30}
              placeholder="新分类名称（最多 30 字）"
              aria-label="新分类名称"
              onChange={(event) => setNewFolderName(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === 'Enter') handleCreateFolder();
                if (event.key === 'Escape') {
                  setCreatingFolder(false);
                  setNewFolderName('');
                }
              }}
            />
            <button
              type="button"
              className="mini-btn solid"
              disabled={createFolder.isPending || !newFolderName.trim()}
              onClick={handleCreateFolder}
            >
              {createFolder.isPending ? '创建中…' : '创建'}
            </button>
            <button
              type="button"
              className="mini-btn"
              onClick={() => {
                setCreatingFolder(false);
                setNewFolderName('');
              }}
            >
              取消
            </button>
          </span>
        ) : (
          <button
            type="button"
            className={styles.folderAddBtn}
            onClick={() => {
              setCreatingFolder(true);
              setRenamingFolder(false);
              setConfirmingDelete(false);
            }}
          >
            ＋ 新建分类
          </button>
        )}
      </div>

      {activeFolderObj && (
        <div className={styles.folderTools}>
          {renamingFolder ? (
            <>
              <input
                autoFocus
                className={styles.folderInput}
                value={renameDraft}
                maxLength={30}
                aria-label="重命名分类"
                onChange={(event) => setRenameDraft(event.target.value)}
                onKeyDown={(event) => {
                  if (event.key === 'Enter') handleRenameFolder();
                  if (event.key === 'Escape') setRenamingFolder(false);
                }}
              />
              <button
                type="button"
                className="mini-btn solid"
                disabled={renameFolder.isPending || !renameDraft.trim()}
                onClick={handleRenameFolder}
              >
                {renameFolder.isPending ? '保存中…' : '保存'}
              </button>
              <button
                type="button"
                className="mini-btn"
                onClick={() => setRenamingFolder(false)}
              >
                取消
              </button>
            </>
          ) : (
            <>
              <span className={styles.folderToolsName}>
                当前分类：<strong>{activeFolderObj.name}</strong>
              </span>
              <button type="button" className="mini-btn" onClick={startRenameFolder}>
                重命名
              </button>
              {confirmingDelete ? (
                <>
                  <span className={styles.folderDangerHint}>
                    删除后其中 {activeFolderObj.count} 条收藏会移回未分类（不会删除收藏）。
                  </span>
                  <button
                    type="button"
                    className={styles.folderDangerBtn}
                    disabled={deleteFolder.isPending}
                    onClick={handleDeleteFolder}
                  >
                    {deleteFolder.isPending ? '删除中…' : '确认删除'}
                  </button>
                  <button
                    type="button"
                    className="mini-btn"
                    onClick={() => setConfirmingDelete(false)}
                  >
                    取消
                  </button>
                </>
              ) : (
                <button
                  type="button"
                  className={styles.folderDangerBtn}
                  onClick={() => setConfirmingDelete(true)}
                >
                  删除分类
                </button>
              )}
            </>
          )}
        </div>
      )}

      {visibleItems.length === 0 && (
        <p className={styles.folderEmpty}>
          {effectiveFolder === ALL_FOLDERS
            ? '还没有收藏。'
            : '这个分类下还没有收藏，可以在每条收藏的下拉框里把卡片移进来。'}
        </p>
      )}

      <div className={styles.list}>
        {visibleItems.map((item) => {
          const card = item.card ?? null;
          const expanded = expandedId === item.item_id;
          const title = card?.title || item.item_id;
          const busy =
            updateBookmark.isPending && updateBookmark.variables?.itemId === item.item_id;
          const isRead = item.status === 'read';

          return (
            <article
              key={item.item_id}
              className={clsx(styles.row, isRead && styles.rowRead)}
            >
              <div className={styles.rowMain}>
                <div className={styles.rowHead}>
                  {card?.category && (
                    <span className={clsx(styles.chip, styles.chipCat)}>
                      {catLabel(card.category)}
                    </span>
                  )}
                  <h3 className={styles.rowTitle}>{title}</h3>
                  {item.folder_name && effectiveFolder === ALL_FOLDERS && (
                    <span className={styles.chip}>📁 {item.folder_name}</span>
                  )}
                  {isRead && <span className={clsx(styles.chip, styles.chipOk)}>已读</span>}
                  {!card && <span className={styles.chipWarn}>卡片已失效</span>}
                </div>

                <p className={styles.rowSummary}>
                  {card ? cardText(card) : '这张卡片已不在知识库中，仅保留了收藏记录本身。'}
                </p>

                {editingNoteId === item.item_id ? (
                  <div className={styles.noteEdit}>
                    <input
                      autoFocus
                      className={styles.noteInput}
                      value={noteDraft}
                      maxLength={500}
                      placeholder="写一句备注：为什么收藏 / 下次重点看什么"
                      aria-label="收藏备注"
                      onChange={(event) => setNoteDraft(event.target.value)}
                      onKeyDown={(event) => {
                        if (event.key === 'Enter') saveNote(item.item_id);
                        if (event.key === 'Escape') setEditingNoteId(null);
                      }}
                    />
                    <button
                      type="button"
                      className="mini-btn solid"
                      disabled={busy}
                      onClick={() => saveNote(item.item_id)}
                    >
                      保存
                    </button>
                    <button
                      type="button"
                      className="mini-btn"
                      onClick={() => setEditingNoteId(null)}
                    >
                      取消
                    </button>
                  </div>
                ) : (
                  item.note && <p className={styles.noteText}>📝 {item.note}</p>
                )}

                <div className={styles.rowFoot}>
                  <span className={styles.rowTime}>收藏于 {fmtRelative(item.created_at)}</span>

                  <span className={styles.rowOps}>
                    <button
                      type="button"
                      className={clsx('mini-btn', isRead && styles.statusBtnRead)}
                      disabled={busy}
                      onClick={() =>
                        updateBookmark.mutate({
                          itemId: item.item_id,
                          patch: { status: isRead ? 'unread' : 'read' },
                        })
                      }
                    >
                      {isRead ? '✓ 已读' : '○ 待看'}
                    </button>

                    <select
                      className={styles.folderSelect}
                      value={item.folder_id ?? ''}
                      disabled={busy}
                      aria-label={`${title} 的分类`}
                      onChange={(event) =>
                        updateBookmark.mutate({
                          itemId: item.item_id,
                          patch: { folder_id: event.target.value || null },
                        })
                      }
                    >
                      <option value="">未分类</option>
                      {folderItems.map((folder) => (
                        <option key={folder.id} value={folder.id}>
                          {folder.name}
                        </option>
                      ))}
                    </select>

                    <button
                      type="button"
                      className="mini-btn"
                      onClick={() => startEditNote(item)}
                    >
                      ✎ 备注
                    </button>

                    <button
                      className="mini-btn"
                      type="button"
                      aria-expanded={expanded}
                      onClick={() => setExpandedId(expanded ? null : item.item_id)}
                    >
                      {expanded ? '收起溯源' : '🔍 溯源'}
                    </button>

                    {card?.link && (
                      <a
                        className="mini-btn"
                        href={card.link}
                        target="_blank"
                        rel="noopener noreferrer"
                      >
                        打开原文
                      </a>
                    )}

                    {card && onStartLearning && (
                      <button
                        className={clsx('mini-btn', 'solid')}
                        type="button"
                        onClick={() => onStartLearning(card)}
                      >
                        继续学习
                      </button>
                    )}

                    <button
                      className="mini-btn"
                      type="button"
                      disabled={pending}
                      onClick={() => toggle(item.item_id)}
                    >
                      取消收藏
                    </button>
                  </span>
                </div>
              </div>

              {expanded && (
                <div className={styles.pvWrap}>
                  <ProvenancePanel
                    data={provenance.data}
                    loading={provenance.isPending}
                    error={provenance.isError}
                    onRetry={() => void provenance.refetch()}
                  />
                </div>
              )}
            </article>
          );
        })}
      </div>
    </div>
  );
}
