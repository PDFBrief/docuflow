import { useEffect, useRef, useState } from 'react'
import Markdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import { Button } from '../../components/common/Button'
import { Icon } from '../../components/common/Icon'
import { deleteChatTurn, fetchChat, sendChat } from '../../services/chat'
import type { ChatMessage } from '../../types/chat'
import { fetchUploadStatus, uploadDocument } from '../../services/preparations'
import { DOCUMENT_UPLOAD_ACCEPT, isSupportedUpload } from '../../services/uploadFiles'
import type { Doc, Notice } from '../../types/workspace'

type Attachment = {
  key: string; file: File; document?: Doc; sent?: boolean
  status: 'uploading' | 'processing' | 'ready' | 'failed'; error?: string
}

const reviewLabels = {
  analysis: '신청서 분석 중 제외',
  location: '입력 위치 확인',
  evidence: '근거 번호 확인',
  information: '정보 확인',
} as const

export function AgentChatPanel({ notice }: { notice: Notice }) {
  const [messages, setMessages] = useState<ChatMessage[]>([])
  const [activeQuestionId, setActiveQuestionId] = useState<string | null>(null)
  const [questionDraft, setQuestionDraft] = useState({ id: '', text: '' })
  const [draft, setDraft] = useState('')
  const [selectedDraft, setSelectedDraft] = useState<ChatMessage | null>(null)
  const [attachments, setAttachments] = useState<Attachment[]>([])
  const [uploading, setUploading] = useState(false)
  const fileInput = useRef<HTMLInputElement>(null)
  const chatInput = useRef<HTMLTextAreaElement>(null)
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
  const pending = useRef<{ content: string; id: string; questionId?: string; draftMessageId?: string } | null>(null)
  const sendController = useRef<AbortController | null>(null)
  const olderController = useRef<AbortController | null>(null)
  const questionMessage = [...messages].reverse().find((message) => message.role === 'assistant' &&
    message.interaction?.type === 'edit_question' && message.interaction.questionId === activeQuestionId)
  useEffect(() => {
    const controller = new AbortController()
    fetchChat(notice.id, controller.signal)
      .then((history) => {
        if (controller.signal.aborted) return
        setMessages(history.messages)
        setActiveQuestionId(history.activeQuestionId ?? null)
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
  useEffect(() => {
    const processing = attachments.filter((item) => item.document && item.status === 'processing')
    if (!processing.length) return
    const controller = new AbortController()
    let timer: ReturnType<typeof setTimeout>
    const poll = async () => {
      const results = await Promise.allSettled(processing.map(async (item) => ({
        key: item.key, result: await fetchUploadStatus(item.document!.downloadUrl, controller.signal),
      })))
      if (controller.signal.aborted) return
      setAttachments((previous) => {
        let changed = false
        const next = previous.map((item) => {
          const response = results.find((entry) => entry.status === 'fulfilled' && entry.value.key === item.key)
          if (response?.status !== 'fulfilled') return item
          const { result } = response.value
          const status = result.status === 'completed' ? 'ready'
            : ['failed', 'cancelled'].includes(result.status) ? 'failed' : 'processing'
          if (status === item.status) return item
          changed = true
          return { ...item, status, error: result.error || undefined } as Attachment
        })
        return changed ? next : previous
      })
      timer = setTimeout(() => { void poll() }, 3000)
    }
    void poll()
    return () => { controller.abort(); clearTimeout(timer) }
  }, [attachments])
  const attachFiles = async (files: FileList | null) => {
    if (!files?.length || uploading) return
    const selected = Array.from(files)
    const unsupported = selected.filter((file) => !isSupportedUpload(file))
    if (unsupported.length) {
      setError('지원하지 않는 확장자입니다: ' + unsupported.map((file) => file.name).join(', '))
      return
    }
    const items: Attachment[] = selected.map((file) => ({ key: crypto.randomUUID(), file, status: 'uploading' }))
    setAttachments((previous) => [...previous, ...items])
    const controller = new AbortController()
    uploadController.current = controller
    setUploading(true)
    setError('')
    try {
      for (const item of items) {
        try {
          const document = await uploadDocument(notice.id, item.file, controller.signal, true)
          if (controller.signal.aborted) return
          setAttachments((previous) => previous.map((entry) => entry.key === item.key
            ? { ...entry, document, status: 'processing' } : entry))
        } catch (reason) {
          if (controller.signal.aborted) return
          setAttachments((previous) => previous.map((entry) => entry.key === item.key
            ? { ...entry, status: 'failed', error: reason instanceof Error ? reason.message : '파일을 업로드하지 못했습니다.' } : entry))
        }
      }
    } finally {
      if (!controller.signal.aborted) setUploading(false)
    }
  }
  const submit = async (choiceAnswer?: string, questionId?: string) => {
    const draftMessageId = questionId ? undefined : selectedDraft?.clientMessageId
    const acceptsAttachments = !draftMessageId && (!questionId || ['reattach', 'filename'].includes(questionMessage?.interaction?.kind ?? ''))
    const sendable = acceptsAttachments ? attachments.filter((item) => item.document && !item.sent && item.status !== 'failed') : []
    const attachmentText = sendable.map((item) => {
      const file = item.document!
      return `첨부파일: ${file.name}\n문서 ID: ${file.id} / 버전 ID: ${file.versionId}\n처리 상태: ${item.status === 'ready' ? '완료' : '처리 중 — 완료 후 초안 작성에 사용 가능'}`
    }).join('\n\n')
    const content = [choiceAnswer ?? (draft.trim() || (sendable.length ? '첨부한 신청서 양식을 확인해 주세요.' : '')), attachmentText].filter(Boolean).join('\n\n')
    if (!content || loading || sending || deleting) return
    if (content.length > 20000) {
      setError('첨부파일 정보를 포함한 메시지가 너무 깁니다. 내용을 줄이거나 파일을 나누어 전송해 주세요.')
      return
    }
    if (!pending.current || pending.current.content !== content || pending.current.questionId !== questionId || pending.current.draftMessageId !== draftMessageId)
      pending.current = { content, id: crypto.randomUUID(), questionId, draftMessageId }
    const controller = new AbortController()
    sendController.current = controller
    setSending(true)
    setError('')
    try {
      const message = await sendChat(notice.id, content, pending.current.id, controller.signal, { replyToQuestionId: questionId, draftMessageId })
      if (controller.signal.aborted) return
      setMessages((previous) => [...previous, ...[message, message.assistantMessage]
        .filter((item) => !previous.some((m) => m.id === item.id))])
      const interaction = message.assistantMessage.interaction
      if (interaction?.type === 'edit_question') setActiveQuestionId(interaction.questionId ?? null)
      if (questionId && interaction?.type === 'draft_edit') setActiveQuestionId(null)
      if (interaction?.type === 'edit_result') {
        setActiveQuestionId(null)
        if (interaction.status === 'stale') {
          const history = await fetchChat(notice.id, controller.signal)
          if (!controller.signal.aborted) setActiveQuestionId(history.activeQuestionId ?? null)
        }
      }
      if (questionId) setQuestionDraft({ id: '', text: '' })
      else setDraft('')
      if ((draftMessageId || questionId) && interaction?.type === 'draft_edit' && interaction.canEditDraft) {
        setSelectedDraft(message.assistantMessage)
      }
      setAttachments((previous) => previous.map((item) => sendable.some((sent) => sent.key === item.key) ? { ...item, sent: true } : item))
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
    if (sending || deleting || loadingOlder || loading) return
    const controller = new AbortController()
    deleteController.current = controller
    setDeleting(turnId)
    setError('')
    try {
      await deleteChatTurn(notice.id, turnId, controller.signal)
      if (controller.signal.aborted) return
      if (list.current) preserveHeight.current = list.current.scrollHeight - list.current.scrollTop
      setMessages((previous) => previous.filter((message) => message.turnId !== turnId))
      if (selectedDraft?.turnId === turnId) setSelectedDraft(null)
      const history = await fetchChat(notice.id, controller.signal)
      if (!controller.signal.aborted) setActiveQuestionId(history.activeQuestionId ?? null)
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
            {items.map((message) => <article className={'chat-message ' + message.role + (message.id === questionMessage?.id ? ' is-question' : '')} key={message.id} tabIndex={message.role === 'assistant' ? 0 : undefined}>
              <span className="chat-message-author">{message.role === 'user' ? '나' : '공고 에이전트'}</span>
              {message.id === questionMessage?.id && <span className="chat-question-badge">✦ 답변을 기다리고 있어요</span>}
              {message.role === 'assistant'
                ? <div className="chat-markdown"><Markdown remarkPlugins={[remarkGfm]} skipHtml
                    components={{ a: ({ children, href }) => <a href={href} target="_blank" rel="noopener noreferrer">{children}</a> }}
                  >{message.content}</Markdown></div>
                : <p>{message.content}</p>}
              {message.role === 'assistant' && (message.interaction?.type === 'draft_review' || message.interaction?.type === 'draft_edit') &&
                (message.interaction.downloadUrl || message.interaction.canEditDraft) && <div className="chat-draft-actions">
                  {message.interaction.downloadUrl && <a className="chat-draft-download" href={message.interaction.downloadUrl}>
                    <Icon name="download" size={16} />
                    <span>{message.interaction.type === 'draft_edit' ? '수정된 초안 다운로드' : '초안 파일 다운로드'}</span>
                  </a>}
                  {message.interaction.canEditDraft && <Button className="chat-draft-download"
                    disabled={loading || sending || deleting !== null} aria-pressed={selectedDraft?.id === message.id}
                    onClick={() => { setSelectedDraft(message); chatInput.current?.focus() }}>이 초안 수정</Button>}
                </div>}
              {message.interaction?.type === 'draft_review' && !!message.interaction.groups?.length &&
                <details className="chat-draft-review">
                  <summary>확인 필요 사항 ({message.interaction.groups.reduce((count, group) => count + group.items.length, 0)}건)</summary>
                  <div className="chat-draft-review-content">
                    {message.interaction.groups.map((group) => <section key={group.category}>
                      <h4>{reviewLabels[group.category]}</h4>
                      <ul>{group.items.map((item, index) => <li key={index}>
                        {item.fieldLabel && !item.message.startsWith(item.fieldLabel) && <strong>{item.fieldLabel}: </strong>}
                        {item.message}
                      </li>)}</ul>
                    </section>)}
                  </div>
                </details>}
              {message.interaction?.type === 'edit_question' && message.id === questionMessage?.id &&
                <div className="chat-question-reply" aria-label="문서 수정 질문에 답변">
                  <label htmlFor={'question-reply-' + message.id}>이 질문에 답변</label>
                  <textarea id={'question-reply-' + message.id} rows={2} maxLength={2000}
                    placeholder="질문에 필요한 답변을 입력해 주세요"
                    value={questionDraft.id === message.interaction.questionId ? questionDraft.text : ''}
                    disabled={sending || loading || deleting !== null}
                    onChange={(event) => setQuestionDraft({ id: message.interaction?.questionId ?? '', text: event.target.value })} />
                  <div className="chat-question-choices">
                  {message.interaction.choices?.map((choice) => <Button key={choice.answer}
                    disabled={sending || loading || deleting !== null}
                    onClick={() => { void submit(choice.answer, message.interaction?.questionId) }}>{choice.label}</Button>)}
                  <Button disabled={sending || loading || deleting !== null || questionDraft.id !== message.interaction.questionId || !questionDraft.text.trim()}
                    onClick={() => { void submit(questionDraft.text.trim(), message.interaction?.questionId) }}>답변 보내기</Button>
                  <Button disabled={sending || loading || deleting !== null}
                    onClick={() => { void submit('취소', message.interaction?.questionId) }}>수정 취소</Button>
                  </div>
                  <small>다른 질문이나 초안 요청은 아래 일반 채팅창에서 보내 주세요.</small>
                </div>}
              <time dateTime={message.createdAt} title={new Date(message.createdAt).toLocaleString('ko-KR', { timeZone: 'Asia/Seoul' })}>
                {new Intl.DateTimeFormat('ko-KR', { timeZone: 'Asia/Seoul', hour: 'numeric', minute: '2-digit' }).format(new Date(message.createdAt))}
              </time>
              {message.role === 'assistant' && <Button className="chat-turn-delete"
                title="사용자 요청과 AI 답변을 함께 삭제" aria-label="이 요청과 답변 삭제"
                disabled={sending || deleting !== null || loadingOlder || loading}
                onClick={() => { void removeTurn(turnId) }}>{deleting === turnId ? '삭제 중…' : '요청·답변 삭제'}</Button>}
            </article>)}
            </div>)}
          </>
        )}
      </div>
      {error && <div className="agent-chat-error" role="alert"><span>{error}</span><Button onClick={() => { setLoading(true); setError(''); setRevision((value) => value + 1) }}>기록 다시 불러오기</Button></div>}
      <form className="agent-chat-compose" onSubmit={(event) => { event.preventDefault(); void submit() }}>
        <input ref={fileInput} type="file" hidden multiple accept={DOCUMENT_UPLOAD_ACCEPT}
          disabled={loading || uploading || selectedDraft !== null} aria-label="신청서 파일 선택"
          onChange={(event) => { void attachFiles(event.target.files); event.target.value = '' }} />
        {selectedDraft && <div className="chat-draft-selection">
          <span role="status">수정 대상 · {selectedDraft.interaction?.draftTitle || '선택한 초안'}</span>
          <Button disabled={sending} onClick={() => setSelectedDraft(null)}>선택 취소</Button>
        </div>}
        {!selectedDraft && attachments.length > 0 && <ul className="chat-attachments" aria-label="첨부파일 처리 상태" aria-live="polite">
          {attachments.map((item) => <li className={'chat-attachment-card ' + item.status} key={item.key}>
            <span className="chat-attachment-icon"><Icon name="file" size={21} /></span>
            <div className="chat-attachment-details">
              {item.document ? <a href={item.document.downloadUrl} title={item.file.name}>{item.file.name}</a> : <strong title={item.file.name}>{item.file.name}</strong>}
              <span>{item.status === 'uploading' ? '업로드 중' : item.status === 'processing' ? '문서 분석·임베딩 중' : item.status === 'ready' ? '사용 준비 완료' : '처리 실패'}{item.sent ? ' · 전송됨' : ''}</span>
              {item.error && <small>{item.error}</small>}
            </div>
            {item.status === 'ready' && <span className="chat-attachment-check"><Icon name="check" size={15} /></span>}
            <Button className="chat-attachment-remove" disabled={sending} aria-label={item.file.name + ' 첨부 목록에서 제거'}
              title="목록에서 제거 (저장된 파일은 유지)"
              onClick={() => setAttachments((previous) => previous.filter((entry) => entry.key !== item.key))}><Icon name="close" size={14} /></Button>
          </li>)}
        </ul>}
        <label className="sr-only" htmlFor="agent-chat-input">이 공고의 에이전트에게 메시지</label>
        <textarea ref={chatInput} id="agent-chat-input" value={draft} maxLength={20000} rows={3} disabled={loading || sending}
          placeholder={selectedDraft ? '초안에서 바꿀 항목과 내용을 적어주세요' : '이 공고에 대한 질문이나 요청을 적어주세요'}
          onChange={(event) => setDraft(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) {
              event.preventDefault()
              void submit()
            }
          }} />
        <div className="chat-compose-toolbar"><Button className="chat-attach-button" disabled={loading || uploading || selectedDraft !== null} onClick={() => fileInput.current?.click()} title="상세 페이지와 동일한 파일 형식을 지원합니다">
          <Icon name="paperclip" size={16} />{uploading ? '업로드 중…' : '파일 첨부'}</Button><span>Enter 전송 · Shift+Enter 줄바꿈</span><Button type="submit" className="chat-send" disabled={loading || sending || deleting !== null || (!draft.trim() && (selectedDraft !== null || !attachments.some((item) => item.document && !item.sent && item.status !== 'failed')))} aria-label="메시지 전송"><Icon name="arrow" size={16} />{sending ? '답변 기다리는 중' : '전송'}</Button></div>
      </form>
      <p className="agent-chat-note">파일은 백그라운드에서 처리됩니다. 처리 중에도 대화할 수 있어요. 저장된 파일은 내 자료에서 확인할 수 있습니다.</p>
    </section>
  )
}
