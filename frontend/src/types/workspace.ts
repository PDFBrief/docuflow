export type OcrStatus = 'done' | 'running' | 'pending'
export type NoticeStatus =
  'open' | 'closing' | 'upcoming' | 'closed' | 'unknown'
export type NoticeFile = {
  name: string
  ext: string
  downloadUrl: string
  ocrStatus: OcrStatus
}
export type Notice = {
  id: string
  title: string
  agency: string
  executingAgency: string
  applicationMethod: string
  contact: string
  applicationUrl: string
  overview: string
  updatedAt: string
  category: string
  regions: string[]
  target: string
  applyStart: string | null
  applyEnd: string | null
  applicationPeriod: string
  status: NoticeStatus
  dDay: number | null
  views: number
  createdAt: string
  url: string
  description: string
  keywords: string
  files: NoticeFile[]
  field: string
  area: string
  period: string
  days: string
}
export type NoticeResponse = {
  searchMode: 'browse' | 'hybrid' | 'text_only'
  total: number
  items: Notice[]
  page: number
  pageSize: number
  fetchedAt: string
  source: string
  sourceTotal: number
  scannedCount: number
  truncated: boolean
}
export type Doc = {
  sourceType?: 'user_upload' | 'generated' | 'announcement'
  draftId?: string | null
  id: string
  name: string
  size: string
  category: string
  relativePath: string
  downloadUrl: string
  byteSize: number
  versionId: string
  versionNumber: number
  processingStatus: string
  createdAt: string
}
export type WorkspaceTab = 'browse' | 'saved'
export type NoticeFilters = {
  q: string
  explorer: string
  region: string
  category: string[]
  status: string[]
  target: string[]
  fileType: string[]
  ocrDone: boolean
  sort: 'deadline' | 'latest' | 'views'
  page: number
}
