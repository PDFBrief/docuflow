import { useEffect, useRef, useState, useCallback } from "react";
import type { Doc, Notice, WorkspaceTab } from "../types/workspace";
import {
  deleteDocument,
  deletePreparation,
  fetchPreparations,
  savePreparation,
  uploadDocument,
} from "../services/preparations";

export function useWorkspace(
  userId: string | null,
  initialNotice: Notice | null = null,
) {
  const [tab, setTab] = useState<WorkspaceTab>("browse");
  const [savedNotices, setSavedNotices] = useState<Notice[]>([]);
  const [activeNotice, setActiveNotice] = useState<Notice | null>(
    initialNotice,
  );
  const [documents, setDocuments] = useState<Record<string, Doc[]>>({});
  const [loading, setLoading] = useState(Boolean(userId));
  const [error, setError] = useState("");
  const [refreshKey, setRefreshKey] = useState(0);
  const refreshDocuments = useCallback(() => setRefreshKey((value) => value + 1), []);
  const [uploadCounts, setUploadCounts] = useState<Record<string, number>>({});
  const [toast, setToast] = useState("");
  const [savingNoticeIds, setSavingNoticeIds] = useState<string[]>([]);
  const [removingNoticeIds, setRemovingNoticeIds] = useState<string[]>([]);
  const toastTimer = useRef<ReturnType<typeof window.setTimeout> | null>(null);
  const generation = useRef(0);
  const alive = useRef(true);
  const requests = useRef(new Set<AbortController>());
  useEffect(() => {
    alive.current = true;
    const activeRequests = requests.current;
    return () => {
      alive.current = false;
      activeRequests.forEach((controller) => controller.abort());
      if (toastTimer.current !== null) window.clearTimeout(toastTimer.current);
    };
  }, []);
  useEffect(() => {
    if (!userId) return;
    const controller = new AbortController();
    const snapshotGeneration = generation.current;
    fetchPreparations(controller.signal)
      .then((items) => {
        if (controller.signal.aborted) return;
        // A completed save/upload/delete makes an earlier snapshot stale. Fetch it again.
        if (snapshotGeneration !== generation.current) {
          setRefreshKey((value) => value + 1);
          return;
        }
        setSavedNotices(items.map((item) => item.notice));
        setDocuments(
          Object.fromEntries(
            items.map((item) => [item.notice.id, item.documents]),
          ),
        );
        setError("");
        setLoading(false);
      })
      .catch((reason) => {
        if (!controller.signal.aborted) {
          setError(
            reason instanceof Error
              ? reason.message
              : "준비 목록을 불러오지 못했습니다.",
          );
          setLoading(false);
        }
      });
    return () => controller.abort();
  }, [userId, refreshKey]);
  const notify = (message: string) => {
    if (!alive.current) return;
    if (toastTimer.current !== null) window.clearTimeout(toastTimer.current);
    setToast(message);
    toastTimer.current = window.setTimeout(() => setToast(""), 4000);
  };
  const requestController = () => {
    const controller = new AbortController();
    requests.current.add(controller);
    return controller;
  };
  const rememberNotice = (notice: Notice) =>
    setSavedNotices((previous) =>
      previous.some((saved) => saved.id === notice.id)
        ? previous
        : [...previous, notice],
    );
  const saveNotice = async (notice: Notice) => {
    if (!userId) return;
    if (
      savingNoticeIds.includes(notice.id) ||
      removingNoticeIds.includes(notice.id)
    )
      return;
    const controller = requestController();
    setSavingNoticeIds((previous) => [...previous, notice.id]);
    try {
      const saved = await savePreparation(notice.id, controller.signal);
      if (!alive.current || controller.signal.aborted) return;
      generation.current += 1;
      rememberNotice(saved.notice);
      setDocuments((previous) =>
        previous[notice.id]
          ? previous
          : { ...previous, [notice.id]: saved.documents },
      );
      notify("내 준비 목록에 저장했어요.");
    } catch (reason) {
      if (!controller.signal.aborted)
        notify(
          reason instanceof Error
            ? reason.message
            : "준비 목록에 저장하지 못했습니다.",
        );
    } finally {
      requests.current.delete(controller);
      if (alive.current)
        setSavingNoticeIds((previous) =>
          previous.filter((id) => id !== notice.id),
        );
    }
  };
  const removeNotice = async (notice: Notice) => {
    if (
      !userId ||
      removingNoticeIds.includes(notice.id) ||
      savingNoticeIds.includes(notice.id) ||
      uploadCounts[notice.id]
    )
      return;
    const controller = requestController();
    setRemovingNoticeIds((previous) => [...previous, notice.id]);
    try {
      await deletePreparation(notice.id, controller.signal);
      if (!alive.current || controller.signal.aborted) return;
      generation.current += 1;
      setSavedNotices((previous) =>
        previous.filter((saved) => saved.id !== notice.id),
      );
      setDocuments((previous) => {
        const remaining = { ...previous };
        delete remaining[notice.id];
        return remaining;
      });
      notify("준비 목록에서 삭제했어요. 파일과 대화는 다시 담으면 복원돼요.");
    } catch (reason) {
      if (!controller.signal.aborted)
        notify(
          reason instanceof Error
            ? reason.message
            : "준비 목록에서 삭제하지 못했습니다.",
        );
    } finally {
      requests.current.delete(controller);
      if (alive.current)
        setRemovingNoticeIds((previous) =>
          previous.filter((id) => id !== notice.id),
        );
    }
  };
  const receiveFiles = async (
    files: FileList | null,
    notice = activeNotice,
  ) => {
    if (
      !files?.length ||
      !notice ||
      !userId ||
      removingNoticeIds.includes(notice.id)
    )
      return;
    if (!savedNotices.some((saved) => saved.id === notice.id)) {
      notify("먼저 공고를 준비 목록에 담아 주세요.");
      return;
    }
    // Copy immediately: the input is reset as soon as this handler returns.
    const selected = Array.from(files);
    const accepted = selected.filter((file) =>
      /\.(zip|pdf|png|jpg|jpeg|hwp|hwpx|docx|xls|xlsx|pptx)$/i.test(file.name),
    );
    if (!accepted.length) {
      notify("지원하는 형식의 파일을 선택해 주세요.");
      return;
    }
    const controller = requestController();
    setUploadCounts((previous) => ({
      ...previous,
      [notice.id]: (previous[notice.id] || 0) + 1,
    }));
    let count = 0;
    let failure = "";
    try {
      for (const file of accepted) {
        if (controller.signal.aborted) break;
        try {
          // Saved at once; extraction and embedding run in the background worker.
          const document = await uploadDocument(
            notice.id,
            file,
            controller.signal,
            true,
          );
          if (!alive.current || controller.signal.aborted) return;
          generation.current += 1;
          rememberNotice(notice);
          setDocuments((previous) => {
            const current = previous[notice.id] || [];
            return {
              ...previous,
              [notice.id]: current.some((doc) => doc.id === document.id)
                ? current.map((doc) =>
                    doc.id === document.id ? document : doc,
                  )
                : [...current, document],
            };
          });
          count += 1;
        } catch (reason) {
          if (controller.signal.aborted) return;
          failure =
            reason instanceof Error
              ? reason.message
              : "파일을 저장하지 못했습니다.";
        }
      }
      const skipped = selected.length - count;
      notify(
        skipped
          ? count +
              "개 저장 · " +
              skipped +
              "개 제외/실패. " +
              (failure || "지원하지 않는 파일 형식입니다.")
          : count + "개 파일을 저장했어요. 문서 분석이 끝나면 회사정보를 준비할 수 있어요.",
      );
    } finally {
      requests.current.delete(controller);
      if (alive.current)
        setUploadCounts((previous) => ({
          ...previous,
          [notice.id]: Math.max(0, (previous[notice.id] || 1) - 1),
        }));
    }
  };
  const removeDocument = async (id: string) => {
    const noticeId = activeNotice?.id;
    if (!noticeId) return;
    const doc = documents[noticeId]?.find((item) => item.id === id);
    if (!doc) return;
    const controller = requestController();
    try {
      await deleteDocument(doc.downloadUrl, controller.signal);
      if (!alive.current || controller.signal.aborted) return;
      generation.current += 1;
      setDocuments((previous) => ({
        ...previous,
        [noticeId]: (previous[noticeId] || []).filter((item) => item.id !== id),
      }));
      notify("파일을 삭제했어요.");
    } catch (reason) {
      if (!controller.signal.aborted)
        notify(
          reason instanceof Error
            ? reason.message
            : "파일을 삭제하지 못했습니다.",
        );
    } finally {
      requests.current.delete(controller);
    }
  };
  return {
    tab,
    savedNotices,
    activeNotice,
    documents,
    toast,
    loading,
    error,
    notify,
    savingNoticeIds,
    removingNoticeIds,
    uploadingNoticeIds: Object.keys(uploadCounts).filter(
      (id) => uploadCounts[id] > 0,
    ),
    activeDocuments: activeNotice ? documents[activeNotice.id] || [] : [],
    reload: () => {
      setLoading(true);
      setError("");
      setRefreshKey((value) => value + 1);
    },
    navigate: (nextTab: WorkspaceTab) => {
      setTab(nextTab);
      setActiveNotice(null);
    },
    openNotice: (notice: Notice) => setActiveNotice(notice),
    closeNotice: () => setActiveNotice(null),
    saveNotice,
    removeNotice,
    receiveFiles,
    removeDocument,
    refreshDocuments,
  };
}
