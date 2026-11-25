import type { Doc, Notice } from '../types/workspace'
import { decorateNotice } from './notices'
export type SavedPreparation = { id: string; notice: Notice; documents: Doc[] }
export type ClassificationCategory = { name: string; description: string }
export type ClassificationView = {
  enabled: boolean
  categories: ClassificationCategory[]
  items: { documentId: string; documentName: string; status: string; tags: string[]; error: string | null;
    paragraphs: { id: string; page: number | null; labels: string[]; quote: string; reviewed?: boolean; needs_review?: boolean }[] }[]
}
export function fetchClassification(noticeId: string, signal?: AbortSignal) {
  return request<ClassificationView>(`/api/preparations/${encodeURIComponent(noticeId)}/classification`, { signal })
}
export function updateClassification(noticeId: string, enabled: boolean, categories: ClassificationCategory[]) {
  return request<ClassificationView>(`/api/preparations/${encodeURIComponent(noticeId)}/classification`, {
    method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ enabled, categories }),
  })
}
export function retryClassification(noticeId: string) {
  return request<ClassificationView>(`/api/preparations/${encodeURIComponent(noticeId)}/classification/retry`, { method: 'POST' })
}
export function editClassification(noticeId: string, documentId: string, paragraphId: string, labels: string[]) {
  return request<ClassificationView>(`/api/preparations/${encodeURIComponent(noticeId)}/classification/${documentId}`, {
    method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ paragraph_id: paragraphId, labels }),
  })
}
async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const response = await fetch(path, { ...init, credentials: 'include' })
  const body = response.status === 204 ? null : await response.json().catch(() => null)
  if (!response.ok) {
    if (response.status === 401) throw new Error('로그인이 만료되었습니다. 다시 로그인해 주세요.')
    throw new Error(typeof body?.detail === 'string' ? body.detail : '저장 공간에 연결하지 못했습니다. 다시 시도해 주세요.')
  }
  return body as T
}
export async function fetchPreparations(signal: AbortSignal) {
  const result = await request<{ items: SavedPreparation[] }>('/api/preparations', { signal })
  return result.items.map((item) => ({ ...item, notice: decorateNotice(item.notice) }))
}
export async function savePreparation(noticeId: string, signal: AbortSignal) {
  const result = await request<SavedPreparation>('/api/preparations/' + encodeURIComponent(noticeId), { method: 'PUT', signal })
  return { ...result, notice: decorateNotice(result.notice) }
}
export function uploadDocument(noticeId: string, file: File, signal: AbortSignal, backgroundProcessing = false) {
  const data = new FormData()
  data.append('file', file, file.name)
  if (backgroundProcessing) data.append('background_processing', 'true')
  data.append('relative_path', file.webkitRelativePath || file.name)
  return request<Doc>('/api/preparations/' + encodeURIComponent(noticeId) + '/documents', { method: 'POST', body: data, signal })
}
export function deleteDocument(downloadUrl: string, signal: AbortSignal) {
  return request<void>(downloadUrl, { method: 'DELETE', signal })
}

export function deletePreparation(noticeId: string, signal: AbortSignal) {
  return request<void>('/api/preparations/' + encodeURIComponent(noticeId), { method: 'DELETE', signal })
}

export type CompanyInformationStatus = {
  id?: string
  version?: number
  status: 'not_created' | 'queued' | 'running' | 'ready' | 'needs_review' | 'failed' | 'superseded'
  incomplete?: boolean
  partialResultAvailable?: boolean
  resultDocumentId?: string
  readyForDraft: boolean
  availableDocumentId?: string | null
  stale: boolean
  /** Uploads added after the A that drafts use; that A stays usable, these files are not in it. */
  unreflectedUploads?: string[]
  unitCount: number
  verificationCounts?: { verified: number; pending: number; rejected: number } | null
  reviewItems?: unknown[]
  missingInformation?: unknown[]
  error?: string | null
  stage?: string | null
  progress?: { percent: number; label: string; completed?: number; total?: number; completed_requirements?: number; processed_batches?: number; known_batches?: number } | null
  untilComplete?: { enabled: boolean; round: number; maxRounds: number; stopped?: string | null } | null
  requirementCounts?: { total: number; unchecked: number } | null
  queue?: { ahead: number; running: number; waitMinutes: number } | null
}
export function fetchCompanyInformation(noticeId: string, signal: AbortSignal) {
  return request<CompanyInformationStatus>(`/api/preparations/${encodeURIComponent(noticeId)}/company-information`, { signal })
}
export function prepareCompanyInformation(noticeId: string, signal: AbortSignal, untilComplete = false) {
  const query = untilComplete ? '?until_complete=true' : ''
  return request<CompanyInformationStatus>(`/api/preparations/${encodeURIComponent(noticeId)}/company-information${query}`, { method: 'POST', signal })
}
export function stopCompanyInformation(noticeId: string, signal: AbortSignal) {
  return request<CompanyInformationStatus>(`/api/preparations/${encodeURIComponent(noticeId)}/company-information/stop`, { method: 'POST', signal })
}

export type UploadProcessingStatus = {
  documentId: string; versionId: string
  status: 'queued' | 'running' | 'completed' | 'failed' | 'cancelled'
  error: string | null
  queue?: { ahead: number | null; running: number; retrying?: boolean } | null
}
export function fetchUploadStatus(downloadUrl: string, signal: AbortSignal) {
  return request<UploadProcessingStatus>(downloadUrl + '/status', { signal })
}

export type CompanyInformationResult = { id: string; status: string; incomplete: boolean; content: string; warning: string | null; unitCount: number }
export function companyInformationResultUrl(noticeId: string, documentId: string) {
  return `/api/preparations/${encodeURIComponent(noticeId)}/company-information/${encodeURIComponent(documentId)}/result`
}
export function fetchCompanyInformationResult(noticeId: string, documentId: string, signal: AbortSignal) {
  return request<CompanyInformationResult>(companyInformationResultUrl(noticeId, documentId), { signal })
}
