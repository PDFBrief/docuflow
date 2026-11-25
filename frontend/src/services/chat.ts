import type { ChatHistory, ChatReply, ChatProgress } from '../types/chat'

async function request<T>(path: string, options: RequestInit = {}): Promise<T> {
  const response = await fetch(path, { ...options, credentials: 'include' })
  const data = await response.json().catch(() => null)
  if (!response.ok) {
    if (response.status === 401) throw new Error('로그인이 만료되었습니다. 다시 로그인해 주세요.')
    throw new Error(typeof data?.detail === 'string' ? data.detail : '대화를 불러오거나 저장하지 못했습니다.')
  }
  return data as T
}
function url(noticeId: string) {
  return '/api/notices/' + encodeURIComponent(noticeId) + '/chat/messages'
}
export function deleteChatTurn(noticeId: string, turnId: string, signal: AbortSignal) {
  return request<void>('/api/notices/' + encodeURIComponent(noticeId) + '/chat/turns/' + encodeURIComponent(turnId),
    { method: 'DELETE', signal })
}
export function fetchChat(noticeId: string, signal: AbortSignal, before?: string) {
  return request<ChatHistory>(url(noticeId) + (before ? '?before=' + encodeURIComponent(before) : ''), { signal })
}
export function sendChat(noticeId: string, content: string, clientMessageId: string, signal: AbortSignal,
  target: { replyToQuestionId?: string; draftMessageId?: string } = {}) {
  return request<ChatReply>(url(noticeId), { method: 'POST', signal,
    headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ content, clientMessageId, ...target }) })
}

export function fetchChatProgress(noticeId: string, requestId: string, signal: AbortSignal) {
  return request<ChatProgress>('/api/notices/' + encodeURIComponent(noticeId) + '/chat/progress/' + encodeURIComponent(requestId), { signal })
}

export function fetchDraftJob(noticeId: string, jobId: string, signal: AbortSignal) {
  return request<ChatProgress>('/api/notices/' + encodeURIComponent(noticeId) + '/chat/draft-jobs/' + encodeURIComponent(jobId), { signal })
}
