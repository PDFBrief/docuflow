import { useEffect, useRef, useState } from 'react'
import type { NoticeFilters, NoticeResponse } from '../types/workspace'
import { fetchNotices, refreshNotices } from '../services/notices'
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
    }, 250)
    return () => {
      controller.abort()
      window.clearTimeout(timer)
    }
  }, [filters, revision])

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
    loading: loading || refreshing,
    error,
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
      setLoading(true)
      setError('')
      try {
        await refreshNotices(controller.signal)
        if (!controller.signal.aborted) {
          setLoading(true)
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
