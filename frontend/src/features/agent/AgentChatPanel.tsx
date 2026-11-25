import { useEffect, useRef, useState } from 'react'
import Markdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import { Button } from '../../components/common/Button'
import { Icon } from '../../components/common/Icon'
import { deleteChatTurn, fetchChat, fetchChatProgress, fetchDraftJob, sendChat } from '../../services/chat'
import type { ChatMessage, ChatProgress } from '../../types/chat'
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

function ProgressBody({ progress, fallback }: { progress: ChatProgress | null; fallback: string }) {
  const measured = !!progress?.total && progress.completed != null
  const percent = measured ? Math.min(100, Math.max(0, progress!.completed! / progress!.total! * 100)) : undefined
  return <div className="chat-pending-body">
    <strong>{progress?.stage || fallback}</strong>
    <div className="chat-skeleton" aria-hidden="true"><i /><i /><i /></div>
    <div className={'chat-progress-track' + (measured ? '' : ' is-indeterminate')}
      role="progressbar" aria-label={progress?.stage || '작업 진행 상태'} aria-valuemin={0} aria-valuemax={100}
      aria-valuenow={percent === undefined ? undefined : Math.round(percent)}>
      <span style={percent === undefined ? undefined : { width: `${percent}%` }} />
    </div>
    <small>{measured
      ? `${progress!.completed} / ${progress!.total}개 처리 · ${Math.round(percent!)}% (현재 단계)`
      : '처리 중 · 이 단계는 전체 작업량을 계산하고 있습니다.'}</small>
  </div>
}

export function AgentChatPanel({ notice, onDocumentsChanged }: { notice: Notice; onDocumentsChanged?: () => void }) {
  const [messages, setMessages] = useState<ChatMessage[]>([])
  const [activeQuestion, setActiveQuestion] = useState<ChatMessage | null>(null)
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
  const [restoredRequest, setRestoredRequest] = useState<string | null>(null)
  const [progress, setProgress] = useState<ChatProgress | null>(null)
  const [submitted, setSubmitted] = useState('')
  const [submittedRequestId, setSubmittedRequestId] = useState<string | null>(null)
  const [failedRequest, setFailedRequest] = useState(false)
  const [selectedChoice, setSelectedChoice] = useState({ id: '', answer: '' })
  const atBottom = useRef(true)
  const [newMessage, setNewMessage] = useState(false)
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
    ['edit_question', 'draft_question'].includes(message.interaction?.type ?? '') && message.interaction?.questionId === activeQuestionId) ?? (activeQuestion?.interaction?.questionId === activeQuestionId ? activeQuestion : null)
  // A background draft answers with a "draft_job" card; the server replaces that
  // message with the result when the job ends, so polling stops on its own.
  const activeJobId = [...messages].reverse().find((message) => message.role === 'assistant'
    && message.interaction?.type === 'draft_job')?.interaction?.jobId ?? null
  const [jobProgress, setJobProgress] = useState<{ jobId: string; progress: ChatProgress } | null>(null)
  useEffect(() => {
    if (!activeJobId) return
    const controller = new AbortController()
    let timer: ReturnType<typeof setTimeout> | undefined
    const poll = async () => {
      try {
        const value = await fetchDraftJob(notice.id, activeJobId, controller.signal)
        if (controller.signal.aborted) return
        setJobProgress({ jobId: activeJobId, progress: value })
        if (value.status !== 'running') {
          const history = await fetchChat(notice.id, controller.signal)
          if (controller.signal.aborted) return
          setMessages(history.messages)
          setActiveQuestionId(history.activeQuestionId ?? null)
          setActiveQuestion(history.activeQuestion ?? null)
          setHasMore(history.hasMore)
          onDocumentsChanged?.()
          return
        }
      } catch {
        // A temporary polling failure keeps the progress card; the next poll retries.
      }
      if (!controller.signal.aborted) timer = setTimeout(() => { void poll() }, 3000)
    }
    void poll()
    return () => { controller.abort(); clearTimeout(timer) }
  }, [notice.id, activeJobId, onDocumentsChanged])
  useEffect(() => {
    const controller = new AbortController()
    fetchChat(notice.id, controller.signal)
      .then((history) => {
        if (controller.signal.aborted) return
        setMessages(history.messages)
        setActiveQuestionId(history.activeQuestionId ?? null)
        setActiveQuestion(history.activeQuestion ?? null)
        setHasMore(history.hasMore)
        if (history.pendingRequest) {
          const request = history.pendingRequest
          pending.current = { id: request.clientMessageId, content: request.content, questionId: request.replyToQuestionId ?? undefined }
          if (request.progress.status !== 'failed') {
            setSubmitted(request.content)
            setSubmittedRequestId(request.clientMessageId)
            setProgress(request.progress)
            setSending(true)
            setRestoredRequest(request.clientMessageId)
          } else {
            setFailedRequest(true)
            setError(request.progress.stage)
          }
        }
      })
      .catch((reason) => {
        if (!controller.signal.aborted) setError(reason instanceof Error ? reason.message : '대화를 불러오지 못했습니다.')
      })
      .finally(() => { if (!controller.signal.aborted) setLoading(false) })
    return () => controller.abort()
  }, [notice.id, revision])
  useEffect(() => {
    if (!restoredRequest) return
    const controller = new AbortController()
    let timer: ReturnType<typeof setTimeout> | undefined
    const poll = async () => {
      try {
        const value = await fetchChatProgress(notice.id, restoredRequest, controller.signal)
        if (controller.signal.aborted) return
        setProgress(value)
        if (value.status !== 'running') {
          const history = await fetchChat(notice.id, controller.signal)
          if (controller.signal.aborted) return
          // The persisted assistant reply is authoritative, not the progress label.
          const turnId = history.messages.find(m => m.role === 'user' && m.clientMessageId === restoredRequest)?.turnId
          const answered = !!turnId && history.messages.some(m => m.role === 'assistant' && m.turnId === turnId)
          if (answered) {
            setMessages(history.messages)
            setActiveQuestionId(history.activeQuestionId ?? null)
            setActiveQuestion(history.activeQuestion ?? null)
            setHasMore(history.hasMore)
            pending.current = null
            setRestoredRequest(null); setSending(false); setProgress(null); setSubmitted('')
            setFailedRequest(false); setError('')
            onDocumentsChanged?.()
            return
          }
          if (value.status === 'failed') {
            setRestoredRequest(null); setSending(false); setProgress(null); setSubmitted('')
            setFailedRequest(true); setError(value.stage || '요청 처리에 실패했습니다. 다시 시도해 주세요.')
            return
          }
        }
      } catch {
        // A temporary polling failure must not remove the waiting bubble.
      }
      if (!controller.signal.aborted) timer = setTimeout(() => { void poll() }, 1500)
    }
    void poll()
    return () => { controller.abort(); clearTimeout(timer) }
  }, [notice.id, restoredRequest, onDocumentsChanged])
  useEffect(() => () => {
    uploadController.current?.abort()
    sendController.current?.abort()
    olderController.current?.abort()
    deleteController.current?.abort()
  }, [])
  useEffect(() => {
    if (!list.current) return
    if (preserveHeight.current !== null) list.current.scrollTop = list.current.scrollHeight - preserveHeight.current
    else if (atBottom.current) list.current.scrollTop = list.current.scrollHeight
    else setNewMessage(true)
    preserveHeight.current = null
  }, [messages, sending])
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
      if (results.some(entry => entry.status === 'fulfilled' && entry.value.result.status === 'completed')) onDocumentsChanged?.()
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
  }, [attachments, onDocumentsChanged])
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
  const submit = async (choiceAnswer?: string, questionId?: string, retry = false) => {
    const draftMessageId = questionId ? undefined : retry ? pending.current?.draftMessageId : selectedDraft?.clientMessageId
    const acceptsAttachments = !draftMessageId && (!questionId || ['reattach', 'filename'].includes(questionMessage?.interaction?.kind ?? ''))
    const sendable = acceptsAttachments && choiceAnswer !== '취소' ? attachments.filter((item) => item.document && !item.sent && item.status !== 'failed' && (!retry || pending.current?.content.includes(item.document.id))) : []
    const attachmentText = sendable.map((item) => {
      const file = item.document!
      return `첨부파일: ${file.name}\n문서 ID: ${file.id} / 버전 ID: ${file.versionId}\n처리 상태: ${item.status === 'ready' ? '완료' : '처리 중 — 완료 후 초안 작성에 사용 가능'}`
    }).join('\n\n')
    const content = retry && pending.current ? pending.current.content : [choiceAnswer ?? (draft.trim() || (sendable.length ? '첨부한 신청서 양식을 확인해 주세요.' : '')), attachmentText].filter(Boolean).join('\n\n')
    if (!content || loading || sending || deleting) return
    if (content.length > 20000) {
      setError('첨부파일 정보를 포함한 메시지가 너무 깁니다. 내용을 줄이거나 파일을 나누어 전송해 주세요.')
      return
    }
    if (!pending.current || pending.current.content !== content || pending.current.questionId !== questionId || pending.current.draftMessageId !== draftMessageId)
      pending.current = { content, id: crypto.randomUUID(), questionId, draftMessageId }
    const controller = new AbortController()
    sendController.current = controller
    setFailedRequest(false)
    setSubmitted(content)
    setSubmittedRequestId(pending.current.id)
    setProgress({ stage: '요청 접수 중', status: 'running' })
    setSending(true)
    setError('')
    const pollController = new AbortController()
    let pollTimer: ReturnType<typeof setTimeout> | undefined
    const poll = async () => {
      try {
        const value = await fetchChatProgress(notice.id, pending.current!.id, pollController.signal)
        if (!pollController.signal.aborted) setProgress(value)
      } catch { /* The reply request remains authoritative if polling is interrupted. */ }
      if (!pollController.signal.aborted) pollTimer = setTimeout(() => { void poll() }, 1500)
    }
    pollTimer = setTimeout(() => { void poll() }, 500)
    let recovering = false
    try {
      const message = await sendChat(notice.id, content, pending.current.id, controller.signal, { replyToQuestionId: questionId, draftMessageId })
      if (controller.signal.aborted) return
      setMessages((previous) => [...previous, ...[message, message.assistantMessage]
        .filter((item) => !previous.some((m) => m.id === item.id))])
      const interaction = message.assistantMessage.interaction
      // A successful turn may create a draft or update its current output version.
      onDocumentsChanged?.()
      if (interaction?.type === 'edit_question' || interaction?.type === 'draft_question') { setActiveQuestionId(interaction.questionId ?? null); setActiveQuestion(message.assistantMessage) }
      if (interaction?.type === 'edit_result') {
        setActiveQuestionId(null)
        if (interaction.status === 'stale') {
          const history = await fetchChat(notice.id, controller.signal)
          if (!controller.signal.aborted) { setActiveQuestionId(history.activeQuestionId ?? null); setActiveQuestion(history.activeQuestion ?? null) }
        }
      }
      if (questionId && interaction?.type !== 'edit_question' && interaction?.type !== 'draft_question') setActiveQuestionId(null)
      if (questionId) setQuestionDraft({ id: '', text: '' })
      else setDraft('')
      if ((draftMessageId || questionId) && interaction?.type === 'draft_edit' && interaction.canEditDraft) {
        setSelectedDraft(message.assistantMessage)
      }
      setAttachments((previous) => previous.map((item) => sendable.some((sent) => sent.key === item.key) ? { ...item, sent: true } : item))
      pending.current = null
    } catch (reason) {
      if (!controller.signal.aborted) {
        try {
          const history = await fetchChat(notice.id, controller.signal)
          if (!controller.signal.aborted && history.pendingRequest?.clientMessageId === pending.current?.id
            && history.pendingRequest?.progress.status === 'running') {
            recovering = true
            setMessages(history.messages)
            setProgress(history.pendingRequest.progress)
            setRestoredRequest(history.pendingRequest.clientMessageId)
          }
        } catch { /* Preserve the original request error if recovery is unavailable. */ }
        if (!controller.signal.aborted && !recovering) { setFailedRequest(true); setError(reason instanceof Error ? reason.message : '메시지를 저장하지 못했습니다.') }
      }
    } finally {
      pollController.abort()
      clearTimeout(pollTimer)
      if (!controller.signal.aborted && !recovering) { setSending(false); setProgress(null); setSubmitted('') }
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
      if (!controller.signal.aborted) { setActiveQuestionId(history.activeQuestionId ?? null); setActiveQuestion(history.activeQuestion ?? null) }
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
      </header>
      <div className="agent-chat-context"><Icon name="folder" size={14} /><span title={notice.title}>{notice.title}</span></div>
      <div ref={list} className="agent-chat-messages" role="log" aria-label="이 공고의 대화 기록" aria-live="polite" aria-busy={loading || sending}
        onScroll={() => { if (list.current) { atBottom.current = list.current.scrollHeight - list.current.scrollTop - list.current.clientHeight < 50; if (atBottom.current) setNewMessage(false) } }}>
        {loading ? <div className="agent-chat-empty" role="status">대화 기록을 불러오는 중…</div> : (
          <>
            {hasMore && <Button className="chat-load-older" disabled={loadingOlder || deleting !== null} onClick={loadOlder}>{loadingOlder ? '불러오는 중…' : '이전 대화 불러오기'}</Button>}
            {!messages.length && !error && !sending && <div className="agent-chat-empty">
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
              {message.role === 'assistant' && message.interaction?.type === 'draft_job' &&
                message.interaction.jobId === activeJobId && <div className="chat-draft-job" role="status" aria-label="초안 작성 진행 상태">
                  <ProgressBody progress={jobProgress?.jobId === activeJobId ? jobProgress.progress : null} fallback="초안 작성 대기 중" />
                </div>}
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
              <time dateTime={message.createdAt} title={new Date(message.createdAt).toLocaleString('ko-KR', { timeZone: 'Asia/Seoul' })}>
                {new Intl.DateTimeFormat('ko-KR', { timeZone: 'Asia/Seoul', hour: 'numeric', minute: '2-digit' }).format(new Date(message.createdAt))}
              </time>
              {message.role === 'assistant' && <Button className="chat-turn-delete"
                title="사용자 요청과 AI 답변을 함께 삭제" aria-label="이 요청과 답변 삭제"
                disabled={sending || deleting !== null || loadingOlder || loading}
                onClick={() => { void removeTurn(turnId) }}>{deleting === turnId ? '삭제 중…' : '요청·답변 삭제'}</Button>}
            </article>)}
            </div>)}
            {sending && <>
              {!messages.some(m => m.role === 'user' && m.clientMessageId === submittedRequestId) && <article className="chat-message user"><span className="chat-message-author">나</span><p>{submitted}</p></article>}
              <article className="chat-message assistant chat-pending" role="status" aria-label="답변 생성 중">
                <span className="chat-message-author">공고 에이전트</span>
                <ProgressBody progress={progress} fallback="답변 생성 중" />
              </article>
            </>}
          </>
        )}
      </div>
      {newMessage && <Button className="chat-new-message" onClick={() => { list.current?.scrollTo({ top: list.current.scrollHeight, behavior: 'smooth' }); atBottom.current = true; setNewMessage(false) }}>새 메시지 ↓</Button>}
      {questionMessage && !sending && <section className="chat-response-panel" aria-label="추가 확인" aria-labelledby="chat-response-title">
        <span className="chat-question-badge">{questionMessage.interaction?.inputMode === 'choice' || questionMessage.interaction?.choices?.length ? '선택 필요' : '추가 정보 필요'}</span>
        <h3 id="chat-response-title">{questionMessage.interaction?.prompt || questionMessage.content}</h3>
        {questionMessage.interaction?.choices?.length ? <div className="chat-response-options" role="radiogroup" aria-label="답변 선택">
          {questionMessage.interaction.choices.map(choice => <label key={choice.answer} className="chat-response-option">
            <input type="radio" name="chat-response-choice" value={choice.answer}
              checked={selectedChoice.id === activeQuestionId && selectedChoice.answer === choice.answer}
              disabled={loading || deleting !== null}
              onChange={() => setSelectedChoice({ id: activeQuestionId!, answer: choice.answer })} />
            <span>{choice.label}</span>
          </label>)}
        </div> : <textarea rows={3} maxLength={2000} aria-label="추가 질문 답변"
          value={questionDraft.id === activeQuestionId ? questionDraft.text : ''}
          disabled={loading || deleting !== null}
          onChange={event => setQuestionDraft({ id: activeQuestionId!, text: event.target.value })} />}
        <div className="chat-response-actions">
          <Button disabled={loading || deleting !== null} onClick={() => { void submit('취소', activeQuestionId!) }}>취소</Button>
          <Button className="chat-send" disabled={loading || deleting !== null || (questionMessage.interaction?.choices?.length
            ? selectedChoice.id !== activeQuestionId || !selectedChoice.answer
            : questionDraft.id !== activeQuestionId || !questionDraft.text.trim())}
            onClick={() => { void submit(questionMessage.interaction?.choices?.length ? selectedChoice.answer : questionDraft.text.trim(), activeQuestionId!) }}>
            {questionMessage.interaction?.choices?.length ? '선택 확인' : '답변 전송'}
          </Button>
        </div>
      </section>}
      {error && <div className="agent-chat-error" role="alert"><span>{error}</span>{failedRequest && !sending && <Button disabled={sending} onClick={() => { void submit(undefined, pending.current?.questionId, true) }}>요청 다시 시도</Button>}<Button onClick={() => { setLoading(true); setError(''); setRevision((value) => value + 1) }}>기록 다시 불러오기</Button></div>}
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
          <Icon name="paperclip" size={16} />{uploading ? '업로드 중…' : '파일 첨부'}</Button><span>Enter 전송 · Shift+Enter 줄바꿈</span><Button type="submit" className="chat-send" disabled={loading || sending || deleting !== null || (!draft.trim() && (selectedDraft !== null || !attachments.some((item) => item.document && !item.sent && item.status !== 'failed')))} aria-label="메시지 전송"><Icon name="arrow" size={16} />{sending && <span className="chat-spinner" aria-hidden="true" />}{sending ? '생성 중' : '전송'}</Button></div>
      </form>
    </section>
  )
}
