import { useEffect, useRef, useState } from 'react'
import { initialCategories } from '../data/notices'
import type { Doc, Notice, WorkspaceTab } from '../types/workspace'

export function useWorkspace() {
  const [tab, setTab] = useState<WorkspaceTab>('browse')
  const [savedNotices, setSavedNotices] = useState<Notice[]>([])
  const [activeNotice, setActiveNotice] = useState<Notice | null>(null)
  const selected = activeNotice?.id ?? null
  const [documents, setDocuments] = useState<Record<string, Doc[]>>({})
  const [categories, setCategories] = useState(initialCategories)
  const [toast, setToast] = useState('')
  const toastTimer = useRef<ReturnType<typeof window.setTimeout> | null>(null)

  useEffect(
    () => () => {
      if (toastTimer.current !== null) window.clearTimeout(toastTimer.current)
    },
    [],
  )

  const notify = (message: string) => {
    if (toastTimer.current !== null) window.clearTimeout(toastTimer.current)
    setToast(message)
    toastTimer.current = window.setTimeout(() => setToast(''), 3500)
  }

  const navigate = (nextTab: WorkspaceTab) => {
    setTab(nextTab)
    setActiveNotice(null)
  }

  const saveNotice = (notice: Notice) => {
    setSavedNotices((previous) =>
      previous.some((n) => n.id === notice.id)
        ? previous
        : [...previous, notice],
    )
    notify('내 준비 목록에 추가했어요.')
  }

  const openNotice = (notice: Notice) => {
    setActiveNotice(notice)
    setTab('saved')
  }

  const receiveFiles = (files: FileList | null, notice = activeNotice) => {
    if (!files?.length || !notice) return
    const targetId = notice.id
    const supported = /\.(zip|pdf|png|jpg|jpeg|hwp|hwpx|docx|xlsx|pptx)$/i
    const accepted = Array.from(files).filter((file) =>
      supported.test(file.name),
    )
    const added = accepted.map((file, index) => ({
      id: Date.now() + index,
      name: file.name,
      relativePath: file.webkitRelativePath || file.name,
      size:
        file.size < 1048576
          ? (file.size / 1024).toFixed(1) + ' KB'
          : (file.size / 1048576).toFixed(1) + ' MB',
      category: '미분류',
    }))
    if (added.length) {
      setSavedNotices((previous) =>
        previous.some((saved) => saved.id === notice.id) ? previous : [...previous, notice],
      )
    }
    setDocuments((previous) => ({
      ...previous,
      [targetId]: [...(previous[targetId] || []), ...added],
    }))
    notify(
      accepted.length === files.length
        ? '파일을 목록에 추가했어요. 이 화면에서는 서버에 전송되지 않아요.'
        : '지원하지 않는 형식은 제외했어요.',
    )
  }

  const changeDocumentCategory = (id: number, category: string) => {
    if (selected === null) return
    setDocuments((previous) => ({
      ...previous,
      [selected]: (previous[selected] || []).map((doc) =>
        doc.id === id ? { ...doc, category } : doc,
      ),
    }))
  }

  const removeDocument = (id: number) => {
    if (selected === null) return
    setDocuments((previous) => ({
      ...previous,
      [selected]: (previous[selected] || []).filter((doc) => doc.id !== id),
    }))
  }

  const addCategory = (category: string) => {
    const name = category.trim()
    if (!name || name === '미분류') return
    setCategories((previous) =>
      previous.includes(name) ? previous : [...previous, name],
    )
  }

  const removeCategory = (category: string) => {
    setCategories((previous) => previous.filter((value) => value !== category))
    setDocuments((previous) =>
      Object.fromEntries(
        Object.entries(previous).map(([id, docs]) => [
          id,
          docs.map((doc) =>
            doc.category === category ? { ...doc, category: '미분류' } : doc,
          ),
        ]),
      ),
    )
  }

  const activeDocuments = selected === null ? [] : documents[selected] || []
  const documentCount = Object.values(documents).reduce(
    (count, docs) => count + docs.length,
    0,
  )

  return {
    tab,
    savedNotices,
    categories,
    toast,
    activeNotice,
    activeDocuments,
    documentCount,
    documents,
    notify,
    navigate,
    saveNotice,
    openNotice,
    receiveFiles,
    changeDocumentCategory,
    removeDocument,
    addCategory,
    removeCategory,
    closeNotice: () => setActiveNotice(null),
  }
}
