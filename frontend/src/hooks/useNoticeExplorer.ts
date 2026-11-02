import { useEffect, useRef, useState } from 'react'
import type { NoticeFilters, NoticeResponse } from '../types/workspace'
import { fetchNotices, refreshNotices, fetchNoticeSyncStatus } from '../services/notices'
import {
  DEFAULT_FILTERS,
  readFilters,
  serializeFilters,
} from '../features/notices/noticeQuery'

export function useNoticeExplorer() {
  const [filters, setFilters] = useState<NoticeFilters>(readFilters)
  const [data, setData] = useState<NoticeResponse | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [revision, setRevision] = useState(0)
  const [refreshing, setRefreshing] = useState(false)
  const [syncRunning, setSyncRunning] = useState(false)
  const [syncError, setSyncError] = useState('')
  const refreshRequest = useRef<AbortController | null>(null)
  useEffect(() => () => refreshRequest.current?.abort(), [])
  const [highlighted, setHighlighted] = useState<string | null>(null)

  useEffect(() => {
    const onPopState = () => setFilters(readFilters())
    window.addEventListener('popstate', onPopState)
    return () => window.removeEventListener('popstate', onPopState)
  }, [])

  useEffect(() => {
    const query = serializeFilters(filters).toString()
    const url =
      window.location.pathname +
      (query ? '?' + query : '') +
      window.location.hash
    window.history.replaceState(null, '', url)
    const controller = new AbortController()
    const timer = window.setTimeout(() => {
      setLoading(true)
      setError('')
      fetchNotices(filters, controller.signal)
        .then((result) => {
          if (controller.signal.aborted) return
          const maxPage = Math.max(1, Math.ceil(result.total / result.pageSize))
          if (filters.page > maxPage) {
            setFilters((previous) => ({ ...previous, page: maxPage }))
            return
          }
          setData(result)
          setLoading(false)
        })
        .catch((reason) => {
          if (!controller.signal.aborted) {
            setError(
              reason instanceof Error
                ? reason.message
                : '공고 조회에 실패했습니다.',
            )
            setLoading(false)
          }
        })
    }, 0)
    return () => {
      controller.abort()
      window.clearTimeout(timer)
    }
  }, [filters, revision])

  // Poll independently of filters and keep existing cards visible while the
  // server collects metadata, downloads attachments and extracts their text.
  useEffect(() => {
    const controller = new AbortController()
    let timer: number
    let previous = ''
    const poll = async () => {
      try {
        const state = await fetchNoticeSyncStatus(controller.signal)
        if (controller.signal.aborted) return
        const signature = JSON.stringify(state)
        if (previous && signature !== previous) setRevision((n) => n + 1)
        previous = signature
        setSyncRunning(state.status === 'running')
        setSyncError(state.status === 'failed' ? state.error || '공고 수집에 실패했습니다.' : '')
      } catch {
        // A status endpoint failure must not hide the stored announcement list.
      } finally {
        if (!controller.signal.aborted) timer = window.setTimeout(poll, 3000)
      }
    }
    void poll()
    return () => { controller.abort(); window.clearTimeout(timer) }
  }, [])

  const updateFilters = (patch: Partial<NoticeFilters>) => {
    setLoading(true)
    setFilters((previous) => ({ ...previous, ...patch, page: patch.page ?? 1 }))
  }
  const toggle = (
    key: 'category' | 'status' | 'target' | 'fileType',
    value: string,
  ) => {
    setLoading(true)
    setFilters((previous) => ({
      ...previous,
      page: 1,
      [key]: previous[key].includes(value)
        ? previous[key].filter((v) => v !== value)
        : [...previous[key], value],
    }))
  }
  const resetFilters = () => {
    setLoading(true)
    setFilters({ ...DEFAULT_FILTERS })
  }
  const selectNotice = (id: string) => {
    setHighlighted(id)
    window.requestAnimationFrame(() => {
      const card = document.getElementById('notice-' + id)
      card?.scrollIntoView({
        behavior: window.matchMedia('(prefers-reduced-motion: reduce)').matches
          ? 'instant'
          : 'smooth',
        block: 'center',
      })
    })
  }
  return {
    filters,
    data,
    loading,
    refreshing: refreshing || syncRunning,
    error: error || syncError,
    highlighted,
    updateFilters,
    toggle,
    resetFilters,
    selectNotice,
    retry: async () => {
      if (refreshRequest.current) return
      const controller = new AbortController()
      refreshRequest.current = controller
      setRefreshing(true)
      setError('')
      try {
        await refreshNotices(controller.signal)
        if (!controller.signal.aborted) {
          setRevision((n) => n + 1)
        }
      } catch (reason) {
        if (!controller.signal.aborted) {
          setError(reason instanceof Error ? reason.message : '최신 공고 갱신에 실패했습니다.')
          setLoading(false)
        }
      } finally {
        refreshRequest.current = null
        if (!controller.signal.aborted) setRefreshing(false)
      }
    },
  }
}
