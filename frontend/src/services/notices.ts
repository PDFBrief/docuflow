import type { NoticeResponse, NoticeFilters, Notice } from '../types/workspace'
import {
  deadlineLabel,
  periodLabel,
  serializeFilters,
} from '../features/notices/noticeQuery'

export async function fetchNotices(
  filters: NoticeFilters,
  signal: AbortSignal,
): Promise<NoticeResponse> {
  const params = serializeFilters(filters)
  params.set('page', String(filters.page))
  params.set('pageSize', '20')
  let response: Response
  try {
    response = await fetch('/api/notices?' + params, { signal })
  } catch (error) {
    if (signal.aborted) throw error
    throw new Error(
      '서버에 연결할 수 없습니다. 백엔드 실행 상태를 확인해 주세요.',
    )
  }
  const body = await response.json().catch(() => null)
  if (!response.ok)
    throw new Error(
      typeof body?.detail === 'string'
        ? body.detail
        : '공고를 불러오지 못했습니다.',
    )
  if (!body || !Array.isArray(body.items))
    throw new Error('공고 응답 형식을 확인할 수 없습니다.')
  return {
    ...body,
    items: body.items.map(decorateNotice),
  }
}

export function decorateNotice(item: Notice): Notice {
  return { ...item, field: item.category, area: item.regions.join(' · '),
    period: periodLabel(item), days: deadlineLabel(item) }
}

export async function refreshNotices(signal: AbortSignal): Promise<void> {
  let response: Response
  try {
    response = await fetch('/api/notices/refresh', { method: 'POST', credentials: 'include', signal })
  } catch (error) {
    if (signal.aborted) throw error
    throw new Error('공고 갱신 서버에 연결할 수 없습니다. 백엔드 실행 상태를 확인해 주세요.')
  }
  const body = await response.json().catch(() => null)
  if (!response.ok) throw new Error(typeof body?.detail === 'string'
    ? body.detail : '기업마당에서 최신 공고를 가져오지 못했습니다.')
}

export type NoticeSyncStatus = {
  status: string
  startedAt: string | null
  finishedAt: string | null
  notices: number
  downloaded: number
  failed: number
  error: string | null
}

export async function fetchNoticeSyncStatus(signal: AbortSignal): Promise<NoticeSyncStatus> {
  const response = await fetch('/api/notices/sync/status', { signal, cache: 'no-store' })
  if (!response.ok) throw new Error('공고 수집 상태를 확인하지 못했습니다.')
  return response.json()
}
