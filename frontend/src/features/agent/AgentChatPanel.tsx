import { useEffect, useRef, useState } from 'react'
import Markdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import { Button } from '../../components/common/Button'
import { Icon } from '../../components/common/Icon'
import { deleteChatTurn, fetchChat, sendChat } from '../../services/chat'
import type { ChatMessage } from '../../types/chat'
import { uploadDocument } from '../../services/preparations'
import { DOCUMENT_UPLOAD_ACCEPT, isSupportedUpload } from '../../services/uploadFiles'
import type { Doc, Notice } from '../../types/workspace'

export function AgentChatPanel({ notice }: { notice: Notice }) {
  const [messages, setMessages] = useState<ChatMessage[]>([])
  const [draft, setDraft] = useState('')
  const [attachments, setAttachments] = useState<Doc[]>([])
  const [uploading, setUploading] = useState(false)
  const fileInput = useRef<HTMLInputElement>(null)
  const uploadController = useRef<AbortController | null>(null)
  const [loading, setLoading] = useState(true)
  const [sending, setSending] = useState(false)
  const [deleting, setDeleting] = useState<string | null>(null)
  const deleteController = useRef<AbortController | null>(null)
  const [error, setError] = useState('')
  const [hasMore, setHasMore] = useState(false)
  const [loadingOlder, setLoadingOlder] = useState(false)
  const [revision, setRevision] = useState(0)
  const list = useRef<HTMLDivElement>(null)
  const preserveHeight = useRef<number | null>(null)
  const pending = useRef<{ content: string; id: string } | null>(null)
  const sendController = useRef<AbortController | null>(null)
  const olderController = useRef<AbortController | null>(null)
  useEffect(() => {
    const controller = new AbortController()
    fetchChat(notice.id, controller.signal)
      .then((history) => {
        if (controller.signal.aborted) return
        setMessages(history.messages)
        setHasMore(history.hasMore)
      })
      .catch((reason) => {
        if (!controller.signal.aborted) setError(reason instanceof Error ? reason.message : '대화를 불러오지 못했습니다.')
      })
      .finally(() => { if (!controller.signal.aborted) setLoading(false) })
    return () => controller.abort()
  }, [notice.id, revision])
  useEffect(() => () => {
    uploadController.current?.abort()
    sendController.current?.abort()
    olderController.current?.abort()
    deleteController.current?.abort()
  }, [])
  useEffect(() => {
    if (!list.current) return
    list.current.scrollTop = preserveHeight.current === null
      ? list.current.scrollHeight
      : list.current.scrollHeight - preserveHeight.current
    preserveHeight.current = null
  }, [messages])
  const attachFiles = async (files: FileList | null) => {
    if (!files?.length || uploading || sending || deleting) return
    const selected = Array.from(files)
    const unsupported = selected.filter((file) => !isSupportedUpload(file))
    if (unsupported.length) {
      setError('지원하지 않는 확장자입니다: ' + unsupported.map((file) => file.name).join(', '))
      return
    }
    const controller = new AbortController()
    uploadController.current = controller
    setUploading(true)
    setError('')
    try {
      for (const file of selected) {
        const document = await uploadDocument(notice.id, file, controller.signal)
        if (controller.signal.aborted) return
        setAttachments((previous) => [...previous.filter((item) => item.id !== document.id), document])
      }
    } catch (reason) {
      if (!controller.signal.aborted) setError(reason instanceof Error ? reason.message : '파일을 업로드하지 못했습니다.')
    } finally {
      if (!controller.signal.aborted) setUploading(false)
    }
  }
  const submit = async () => {
    const attachmentText = attachments.map((file) =>
      `첨부파일: ${file.name}\n문서 ID: ${file.id} / 버전 ID: ${file.versionId}`).join('\n\n')
    const content = [draft.trim() || (attachments.length ? '첨부한 신청서 양식을 확인해 주세요.' : ''), attachmentText].filter(Boolean).join('\n\n')
    if (!content || loading || uploading || sending || deleting) return
    if (content.length > 20000) {
      setError('첨부파일 정보를 포함한 메시지가 너무 깁니다. 내용을 줄이거나 파일을 나누어 전송해 주세요.')
      return
    }
    if (!pending.current || pending.current.content !== content)
      pending.current = { content, id: crypto.randomUUID() }
    const controller = new AbortController()
    sendController.current = controller
    setSending(true)
    setError('')
    try {
      const message = await sendChat(notice.id, content, pending.current.id, controller.signal)
      if (controller.signal.aborted) return
      setMessages((previous) => [...previous, ...[message, message.assistantMessage]
        .filter((item) => !previous.some((m) => m.id === item.id))])
      setDraft('')
      setAttachments([])
      pending.current = null
    } catch (reason) {
      if (!controller.signal.aborted) setError(reason instanceof Error ? reason.message : '메시지를 저장하지 못했습니다.')
    } finally {
      if (!controller.signal.aborted) setSending(false)
    }
  }
  const loadOlder = async () => {
    if (!messages.length || loadingOlder || deleting) return
    const controller = new AbortController()
    olderController.current = controller
    setLoadingOlder(true)
    setError('')
    try {
      const history = await fetchChat(notice.id, controller.signal, messages[0].id)
      if (controller.signal.aborted) return
      preserveHeight.current = (list.current?.scrollHeight || 0) - (list.current?.scrollTop || 0)
      setMessages((previous) => [...history.messages, ...previous])
      setHasMore(history.hasMore)
    } catch (reason) {
      if (!controller.signal.aborted) setError(reason instanceof Error ? reason.message : '이전 대화를 불러오지 못했습니다.')
    } finally {
      if (!controller.signal.aborted) setLoadingOlder(false)
    }
  }
  const removeTurn = async (turnId: string) => {
    if (sending || uploading || deleting || loadingOlder || loading) return
    const controller = new AbortController()
    deleteController.current = controller
    setDeleting(turnId)
    setError('')
    try {
      await deleteChatTurn(notice.id, turnId, controller.signal)
      if (controller.signal.aborted) return
      if (list.current) preserveHeight.current = list.current.scrollHeight - list.current.scrollTop
      setMessages((previous) => previous.filter((message) => message.turnId !== turnId))
    } catch (reason) {
      if (!controller.signal.aborted) setError(reason instanceof Error ? reason.message : '대화를 삭제하지 못했습니다.')
    } finally {
      if (!controller.signal.aborted) setDeleting(null)
    }
  }
  const turns = Array.from(messages.reduce((groups, message) => {
    const group = groups.get(message.turnId) ?? []
    group.push(message)
    groups.set(message.turnId, group)
    return groups
  }, new Map<string, ChatMessage[]>()))
  return (
    <section className="agent-chat" aria-label="공고별 에이전트 채팅">
      <header className="agent-chat-header">
        <span className="agent-chat-symbol"><Icon name="chat" size={21} /></span>
        <div><h2>공고 에이전트</h2><p>이 공고의 신청 준비를 함께해요</p></div>
        <span className="agent-chat-status">{sending ? '답변 작성 중' : '로컬 모델 사용'}</span>
      </header>
      <div className="agent-chat-context"><Icon name="folder" size={14} /><span title={notice.title}>{notice.title}</span></div>
      <div ref={list} className="agent-chat-messages" role="log" aria-label="이 공고의 대화 기록" aria-live="polite" aria-busy={loading}>
        {loading ? <div className="agent-chat-empty" role="status">대화 기록을 불러오는 중…</div> : (
          <>
            {hasMore && <Button className="chat-load-older" disabled={loadingOlder || deleting !== null} onClick={loadOlder}>{loadingOlder ? '불러오는 중…' : '이전 대화 불러오기'}</Button>}
            {!messages.length && !error && <div className="agent-chat-empty">
              <span><Icon name="chat" size={27} /></span>
              <h3>이 공고의 첫 대화를 남겨보세요</h3>
              <p>신청 준비에 필요한 질문과 요청을 적어두세요.<br />대화는 이 공고에만 저장돼요.</p>
            </div>}
            {turns.map(([turnId, items]) => <div className="chat-turn" key={turnId}>
            {items.map((message) => <article className={'chat-message ' + message.role} key={message.id} tabIndex={message.role === 'assistant' ? 0 : undefined}>
              <span className="chat-message-author">{message.role === 'user' ? '나' : '공고 에이전트'}</span>
              {message.role === 'assistant'
                ? <div className="chat-markdown"><Markdown remarkPlugins={[remarkGfm]} skipHtml
                    components={{ a: ({ children, href }) => <a href={href} target="_blank" rel="noopener noreferrer">{children}</a> }}
                  >{message.content}</Markdown></div>
                : <p>{message.content}</p>}
              <time dateTime={message.createdAt} title={new Date(message.createdAt).toLocaleString('ko-KR', { timeZone: 'Asia/Seoul' })}>
                {new Intl.DateTimeFormat('ko-KR', { timeZone: 'Asia/Seoul', hour: 'numeric', minute: '2-digit' }).format(new Date(message.createdAt))}
              </time>
              {message.role === 'assistant' && <Button className="chat-turn-delete"
                title="사용자 요청과 AI 답변을 함께 삭제" aria-label="이 요청과 답변 삭제"
                disabled={sending || uploading || deleting !== null || loadingOlder || loading}
                onClick={() => { void removeTurn(turnId) }}>{deleting === turnId ? '삭제 중…' : '요청·답변 삭제'}</Button>}
            </article>)}
            </div>)}
          </>
        )}
      </div>
      {error && <div className="agent-chat-error" role="alert"><span>{error}</span><Button onClick={() => { setLoading(true); setError(''); setRevision((value) => value + 1) }}>기록 다시 불러오기</Button></div>}
      <form className="agent-chat-compose" onSubmit={(event) => { event.preventDefault(); void submit() }}>
        <input ref={fileInput} type="file" hidden multiple accept={DOCUMENT_UPLOAD_ACCEPT}
          disabled={loading || uploading || sending || deleting !== null} aria-label="신청서 파일 선택"
          onChange={(event) => { void attachFiles(event.target.files); event.target.value = '' }} />
        {attachments.length > 0 && <ul className="chat-attachments" aria-label="전송할 첨부파일">
          {attachments.map((file) => <li key={file.id}>
            <a href={file.downloadUrl}>{file.name}</a>
            <Button disabled={sending || uploading} aria-label={file.name + ' 첨부 취소'}
              onClick={() => setAttachments((previous) => previous.filter((item) => item.id !== file.id))}>×</Button>
          </li>)}
        </ul>}
        {uploading && <p role="status">파일 업로드·처리 중입니다. 완료 후 전송할 수 있습니다.</p>}
        <label className="sr-only" htmlFor="agent-chat-input">이 공고의 에이전트에게 메시지</label>
        <textarea id="agent-chat-input" value={draft} maxLength={20000} rows={3} disabled={loading || sending}
          placeholder="이 공고에 대한 질문이나 요청을 적어주세요"
          onChange={(event) => setDraft(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) {
              event.preventDefault()
              void submit()
            }
          }} />
        <div><Button disabled={loading || uploading || sending || deleting !== null} onClick={() => fileInput.current?.click()} title="상세 페이지와 동일한 파일 형식을 지원합니다">
          <Icon name="upload" size={16} />{uploading ? '처리 중…' : '파일 첨부'}</Button><span>Enter 전송 · Shift+Enter 줄바꿈</span><Button type="submit" className="chat-send" disabled={loading || uploading || sending || deleting !== null || (!draft.trim() && !attachments.length)} aria-label="메시지 전송"><Icon name="arrow" size={16} />{sending ? '답변 기다리는 중' : '전송'}</Button></div>
      </form>
      <p className="agent-chat-note">첨부파일은 이 공고의 내 자료에도 저장됩니다. 첨부 취소는 전송 목록에서만 제외합니다.</p>
    </section>
  )
}
