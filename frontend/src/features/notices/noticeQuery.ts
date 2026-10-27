import type { Notice, NoticeFilters } from '../../types/workspace'

export const CATEGORIES = [
  '금융',
  '기술',
  '인력',
  '수출',
  '내수',
  '창업',
  '경영',
  '기타',
]
export const REGIONS = [
  '서울',
  '부산',
  '대구',
  '인천',
  '전남광주',
  '대전',
  '울산',
  '세종',
  '경기',
  '강원',
  '충북',
  '충남',
  '전북',
  '경북',
  '경남',
  '제주',
]
export const TARGETS = ['예비창업자', '소상공인', '중소기업', '스타트업']
export const STATUSES = [
  { value: 'open', label: '접수중' },
  { value: 'closing', label: '마감 임박 (7일 이내)' },
  { value: 'upcoming', label: '접수 예정' },
  { value: 'closed', label: '마감' },
]
export const DEFAULT_FILTERS: NoticeFilters = {
  q: '',
  explorer: '',
  region: '',
  category: [],
  status: [],
  target: [],
  fileType: [],
  ocrDone: false,
  sort: 'deadline',
  page: 1,
}

export function readFilters(): NoticeFilters {
  const p = new URLSearchParams(window.location.search)
  const list = (key: string, allowed: string[]) => [
    ...new Set(
      (p.get(key) || '').split(',').filter((value) => allowed.includes(value)),
    ),
  ]
  const sort = p.get('sort')
  return {
    q: (p.get('q') || '').slice(0, 200),
    explorer: '',
    region: REGIONS.includes(p.get('region') || '') ? p.get('region')! : '',
    category: list('category', CATEGORIES),
    status: list(
      'status',
      STATUSES.map((s) => s.value),
    ),
    target: list('target', TARGETS),
    fileType: list('fileType', ['pdf', 'hwp']),
    ocrDone: p.get('ocrDone') === 'true',
    sort: sort === 'latest' || sort === 'views' ? sort : 'deadline',
    page: Math.max(
      1,
      Math.min(100000, Number.parseInt(p.get('page') || '1', 10) || 1),
    ),
  }
}

export function serializeFilters(filters: NoticeFilters) {
  const p = new URLSearchParams()
  for (const key of ['q', 'region'] as const)
    if (filters[key]) p.set(key, filters[key])
  for (const key of ['category', 'status', 'target', 'fileType'] as const)
    if (filters[key].length) p.set(key, filters[key].join(','))
  if (filters.ocrDone) p.set('ocrDone', 'true')
  if (filters.sort !== 'deadline') p.set('sort', filters.sort)
  if (filters.page !== 1) p.set('page', String(filters.page))
  return p
}

export function deadlineLabel(notice: Pick<Notice, 'status' | 'dDay'>) {
  if (notice.status === 'unknown') return '상시/미정'
  if (notice.status === 'closed') return '마감'
  if (notice.status === 'upcoming') return '접수 예정'
  return notice.dDay === 0 ? '오늘 마감' : 'D-' + notice.dDay
}

export function periodLabel(
  notice: Pick<Notice, 'applyStart' | 'applyEnd' | 'applicationPeriod'>,
) {
  if (!notice.applyStart || !notice.applyEnd) return notice.applicationPeriod
  return (
    notice.applyStart.replaceAll('-', '.') +
    ' – ' +
    notice.applyEnd.replaceAll('-', '.')
  )
}

export function filterSaved(notices: Notice[], f: NoticeFilters) {
  return notices
    .filter(
      (n) =>
        (!f.q ||
          (n.title + n.agency + n.keywords + n.description + n.target)
            .toLowerCase()
            .includes(f.q.toLowerCase())) &&
        (!f.explorer ||
          (n.title + n.files.map((file) => file.name).join(' '))
            .toLowerCase()
            .includes(f.explorer.toLowerCase())) &&
        (!f.region || n.regions.includes(f.region)) &&
        (!f.category.length || f.category.includes(n.category)) &&
        (!f.status.length
          ? n.status !== 'closed'
          : f.status.includes(n.status) ||
            (n.status === 'closing' && f.status.includes('open'))) &&
        (!f.target.length || f.target.some((t) => n.target.includes(t))) &&
        (!(f.fileType.length || f.ocrDone) ||
          n.files.some(
            (file) =>
              (!f.fileType.length ||
                f.fileType.some((t) =>
                  t === 'hwp'
                    ? ['hwp', 'hwpx'].includes(file.ext)
                    : file.ext === t,
                )) &&
              (!f.ocrDone || file.ocrStatus === 'done'),
          )),
    )
    .sort((a, b) => {
      if (f.sort === 'views') return b.views - a.views
      if (f.sort === 'latest') return b.createdAt.localeCompare(a.createdAt)
      const rank = { closing: 0, open: 0, upcoming: 1, unknown: 2, closed: 3 }
      return (
        rank[a.status] - rank[b.status] ||
        Math.abs(a.dDay ?? 1e9) - Math.abs(b.dDay ?? 1e9)
      )
    })
}
