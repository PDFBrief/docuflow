import { DOCUMENT_UPLOAD_ACCEPT } from '../../services/uploadFiles';
import { useRef, useState } from "react";
import type { KeyboardEvent } from "react";
import type { Doc, Notice } from "../../types/workspace";
import { Button } from "../../components/common/Button";
import { Icon } from "../../components/common/Icon";
import { FileBadge } from "../../components/common/FileBadge";
import { buildFileTree, countTreeFiles } from "./fileTree";
import type { FileTreeNode } from "./fileTree";

type Props = {
  uploadingNoticeIds: string[];
  removingNoticeIds: string[];
  onRemoveNotice: (notice: Notice) => void;
  notices: Notice[];
  documents: Record<string, Doc[]>;
  selectedNoticeId: string | null;
  selectedFileId: string | null;
  search: string;
  onSearch: (value: string) => void;
  onNoticeSelect: (notice: Notice) => void;
  onFileSelect: (notice: Notice, doc: Doc) => void;
  onUploadFiles: (notice: Notice, files: FileList | null) => void;
};
export function PersonalFileTree({
  uploadingNoticeIds,
  removingNoticeIds,
  onRemoveNotice,
  notices,
  documents,
  selectedNoticeId,
  selectedFileId,
  search,
  onSearch,
  onNoticeSelect,
  onFileSelect,
  onUploadFiles,
}: Props) {
  const [expanded, setExpanded] = useState<Record<string, boolean>>({});
  const [focused, setFocused] = useState("");
  const tree = useRef<HTMLDivElement>(null);
  const uploadInput = useRef<HTMLInputElement>(null);
  const uploadNotice = useRef<Notice | null>(null);
  const roots = buildFileTree(notices, documents, search);
  const isExpanded = (node: FileTreeNode) =>
    expanded[node.id] ?? node.kind === "notice";
  const toggle = (node: FileTreeNode) =>
    setExpanded((previous) => ({ ...previous, [node.id]: !isExpanded(node) }));
  const visible: { node: FileTreeNode; parent?: FileTreeNode }[] = [];
  const walk = (nodes: FileTreeNode[], parent?: FileTreeNode) => {
    nodes.forEach((node) => {
      visible.push({ node, parent });
      if (search || isExpanded(node)) walk(node.children, node);
    });
  };
  walk(roots);
  const focusedId = visible.some(({ node }) => node.id === focused)
    ? focused
    : visible[0]?.node.id;
  const focus = (id: string | undefined) => {
    if (!id) return;
    setFocused(id);
    Array.from(
      tree.current?.querySelectorAll<HTMLElement>('[role="treeitem"]') || [],
    )
      .find((element) => element.dataset.key === id)
      ?.focus();
  };
  const activate = (node: FileTreeNode) => {
    setFocused(node.id);
    if (node.kind === "file" && node.document)
      onFileSelect(node.notice, node.document);
    else {
      if (node.kind !== "file") toggle(node);
      if (node.kind === "notice") onNoticeSelect(node.notice);
    }
  };
  const onKey = (event: KeyboardEvent<HTMLDivElement>, node: FileTreeNode) => {
    if (event.target !== event.currentTarget) return;
    const index = visible.findIndex((item) => item.node.id === node.id);
    if (
      [
        "ArrowDown",
        "ArrowUp",
        "ArrowRight",
        "ArrowLeft",
        "Home",
        "End",
        "Enter",
        " ",
      ].includes(event.key)
    )
      event.preventDefault();
    if (event.key === "ArrowDown")
      focus(visible[Math.min(index + 1, visible.length - 1)]?.node.id);
    if (event.key === "ArrowUp")
      focus(visible[Math.max(index - 1, 0)]?.node.id);
    if (event.key === "Home") focus(visible[0]?.node.id);
    if (event.key === "End") focus(visible.at(-1)?.node.id);
    if (event.key === "ArrowRight" && node.kind !== "file") {
      if (search || isExpanded(node)) focus(node.children[0]?.id);
      else toggle(node);
    }
    if (event.key === "ArrowLeft") {
      if (!search && node.kind !== "file" && isExpanded(node)) toggle(node);
      else focus(visible[index]?.parent?.id);
    }
    if (event.key === "Enter" || event.key === " ") activate(node);
  };
  const render = (node: FileTreeNode, level: number) => {
    const open = Boolean(search) || isExpanded(node);
    const selected =
      node.kind === "file"
        ? node.document?.id === selectedFileId &&
          selectedNoticeId === node.notice.id
        : node.kind === "notice" && selectedNoticeId === node.notice.id;
    const extension = node.document?.name.split(".").pop() || "file";
    return (
      <div
        key={node.id}
        className="personal-tree-node"
        role="treeitem"
        aria-label={node.name}
        aria-level={level}
        aria-expanded={node.kind !== "file" ? open : undefined}
        aria-selected={selected}
        tabIndex={focusedId === node.id ? 0 : -1}
        data-key={node.id}
        onFocus={(event) => {
          if (event.target === event.currentTarget) setFocused(node.id);
        }}
        onKeyDown={(event) => onKey(event, node)}
      >
        <div
          className={
            "personal-tree-row " + node.kind + (selected ? " selected" : "")
          }
          onClick={() => activate(node)}
          title={node.name}
        >
          <span className={"tree-arrow" + (open ? " expanded" : "")}>
            {node.children.length > 0 && <Icon name="chevron" size={12} />}
          </span>
          {node.kind === "file" ? (
            <FileBadge ext={extension} />
          ) : (
            <span className={"personal-folder " + node.kind}>
              <Icon name="folder" size={15} />
            </span>
          )}
          <span className="tree-title">{node.name}</span>
          {node.kind === "notice" && (
            <>
              <span className="tree-count">{countTreeFiles(node)}</span>
              <Button
                className="tree-upload-button"
                disabled={
                  uploadingNoticeIds.includes(node.notice.id) ||
                  removingNoticeIds.includes(node.notice.id)
                }
                aria-label={node.name + " 서류 업로드"}
                title="서류 업로드"
                onClick={(event) => {
                  event.stopPropagation();
                  uploadNotice.current = node.notice;
                  uploadInput.current?.click();
                }}
              >
                <Icon name="upload" size={13} />
                <span>
                  {uploadingNoticeIds.includes(node.notice.id)
                    ? "저장 중"
                    : "업로드"}
                </span>
              </Button>
              <Button
                className="tree-remove-button"
                aria-label={node.name + " 준비 목록에서 삭제"}
                title="준비 목록에서 삭제 (파일·대화 보관)"
                disabled={
                  uploadingNoticeIds.includes(node.notice.id) ||
                  removingNoticeIds.includes(node.notice.id)
                }
                onClick={(event) => {
                  event.stopPropagation();
                  onRemoveNotice(node.notice);
                }}
              >
                <Icon name="close" size={12} />
              </Button>
            </>
          )}
        </div>
        {(node.children.length > 0 || node.kind === "notice") && open && (
          <div className="personal-tree-children" role="group">
            {node.children.length ? (
              node.children.map((child) => render(child, level + 1))
            ) : (
              <div className="tree-empty-notice">서류를 업로드해 주세요.</div>
            )}
          </div>
        )}
      </div>
    );
  };
  return (
    <>
      <input
        ref={uploadInput}
        type="file"
        multiple
        hidden
        accept={DOCUMENT_UPLOAD_ACCEPT}
        onChange={(event) => {
          const notice = uploadNotice.current;
          if (notice && event.target.files?.length) {
            onUploadFiles(notice, event.target.files);
            setExpanded((previous) => ({
              ...previous,
              ["notice:" + notice.id]: true,
            }));
          }
          event.target.value = "";
          uploadNotice.current = null;
        }}
      />
      <label className="explorer-search">
        <Icon name="search" size={16} />
        <input
          aria-label="내 공고·파일 검색"
          placeholder="내 공고·파일 검색"
          value={search}
          onChange={(event) => onSearch(event.target.value)}
          maxLength={200}
        />
        {search && (
          <Button
            className="icon-button"
            aria-label="내 파일 검색 초기화"
            onClick={() => onSearch("")}
          >
            <Icon name="close" size={14} />
          </Button>
        )}
      </label>
      <div className="explorer-caption">
        <strong>준비 중인 공고</strong>
        <span>
          공고 {roots.length} · 파일{" "}
          {roots.reduce((count, root) => count + countTreeFiles(root), 0)}
        </span>
      </div>
      <div
        ref={tree}
        className="notice-tree personal-file-tree"
        role="tree"
        aria-label="내 업로드 파일 탐색기"
      >
        {roots.length ? (
          roots.map((root) => render(root, 1))
        ) : (
          <div className="personal-tree-empty">
            <Icon name="folder" size={28} />
            <strong>
              {search ? "검색 결과가 없어요" : "준비 중인 공고가 없어요"}
            </strong>
            <p>
              {search
                ? "공고명이나 파일명을 바꿔 검색해 보세요."
                : "지원사업에서 준비할 공고를 담아 주세요."}
            </p>
          </div>
        )}
      </div>
      <div className="personal-tree-note">
        공고 옆 업로드 버튼으로 서류를 추가하세요.
      </div>
    </>
  );
}
