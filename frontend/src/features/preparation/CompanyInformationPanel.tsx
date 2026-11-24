import { useEffect, useRef, useState } from 'react'
import Markdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import type { Doc } from '../../types/workspace'
import { Button } from '../../components/common/Button'
import { fetchCompanyInformation, prepareCompanyInformation, stopCompanyInformation, fetchCompanyInformationResult, companyInformationResultUrl } from '../../services/preparations'
import type { CompanyInformationStatus, CompanyInformationResult } from '../../services/preparations'

type Props = { noticeId: string; documents: Doc[]; uploading: boolean; processingDocuments?: number; failedDocuments?: number }
const labels: Record<string, string> = {
  not_created: '회사정보를 준비해 주세요', queued: '회사정보 준비 대기 중', running: '회사정보를 준비하고 있습니다',
  ready: '회사정보 준비 완료', needs_review: '회사정보 준비 종료 · 근거 확인 필요', failed: '오류로 인해 완성되지 않은 문서입니다',
  superseded: '자료가 변경되어 다시 준비해야 합니다',
}
// Why "generate to the end" stopped before every requirement was checked.
const stopReasons: Record<string, string> = {
  user: '끝까지 생성을 중지했습니다. 저장된 결과까지 사용할 수 있습니다.',
  viewer_left: '화면을 닫아 끝까지 생성을 멈췄습니다. 다시 누르면 이어서 확인합니다.',
  no_progress: '이번 회차에 새로 확인한 항목이 없어 끝까지 생성을 멈췄습니다.',
  round_limit: '최대 회차에 도달해 끝까지 생성을 멈췄습니다. 다시 누르면 이어서 확인합니다.',
}

export function CompanyInformationPanel({ noticeId, documents, uploading, processingDocuments = 0, failedDocuments = 0 }: Props) {
  // A is built only from fully processed documents; the server checks this too.
  const documentsNotReady = processingDocuments > 0 || failedDocuments > 0
  const [status, setStatus] = useState<CompanyInformationStatus | null>(null)
  const [error, setError] = useState('')
  const [result, setResult] = useState<CompanyInformationResult | null>(null)
  const [loadingResultId, setLoadingResultId] = useState<string | null>(null)
  const loadingResult = loadingResultId !== null
  const resultRequest = useRef<AbortController | null>(null)
  useEffect(() => {
    resultRequest.current?.abort()
    return () => resultRequest.current?.abort()
  }, [noticeId, status?.id])
  async function showResult(documentId: string | null | undefined) {
    if (!documentId || loadingResult) return
    const controller = new AbortController(); resultRequest.current?.abort(); resultRequest.current = controller
    setLoadingResultId(documentId); setError('')
    try {
      const value = await fetchCompanyInformationResult(noticeId, documentId, controller.signal)
      if (!controller.signal.aborted) setResult(value)
    } catch (reason) {
      if (!controller.signal.aborted) setError(reason instanceof Error ? reason.message : '회사정보 문서를 불러오지 못했습니다.')
    } finally {
      if (!controller.signal.aborted) setLoadingResultId(null)
    }
  }
  const [submitting, setSubmitting] = useState(false)
  const request = useRef<AbortController | null>(null)
  const submission = useRef<AbortController | null>(null)
  useEffect(() => () => { submission.current?.abort() }, [noticeId])
  const documentsKey = documents.map(d => `${d.id}:${d.versionId}`).sort().join(',')
  const busy = status?.status === 'queued' || status?.status === 'running'
  const untilComplete = busy && !!status?.untilComplete?.enabled
  const counts = status?.requirementCounts
  // While a round runs, the newest saved round is what the screen and a draft use.
  const savedDuringRun = busy && status?.readyForDraft ? status.availableDocumentId : null
  // One document is shown at a time, below the whole panel (text and buttons) so it gets the full width.
  const viewerLabel = !result ? null
    : savedDuringRun && result.id === savedDuringRun ? '저장된 회사정보 문서'
    : status?.resultDocumentId && result.id === status.resultDocumentId && status.partialResultAvailable ? '미완성 회사정보 문서'
    : status?.resultDocumentId && result.id === status.resultDocumentId && status.status === 'ready' ? '회사정보 문서'
    : null
  const stopNote = !busy && status?.untilComplete?.stopped ? stopReasons[status.untilComplete.stopped] : undefined
  const percent = status?.status === 'needs_review' ? 100 : status?.progress?.percent ?? (status?.status === 'ready' ? 100 : busy && status.status === 'running' ? undefined : 0)
  const progressLabel = status?.status === 'needs_review' ? '처리 종료 · 근거 확인 필요' : status?.progress?.label ?? labels[status?.status ?? 'not_created']

  useEffect(() => {
    let stopped = false
    let timer: ReturnType<typeof setTimeout> | undefined
    async function refresh() {
      const controller = new AbortController()
      request.current?.abort()
      request.current = controller
      let pollAgain = false
      try {
        const value = await fetchCompanyInformation(noticeId, controller.signal)
        if (!stopped && !controller.signal.aborted) { setStatus(value); setError('') }
        pollAgain = value.status === 'queued' || value.status === 'running' || uploading
      } catch (e) {
        if (!stopped && !controller.signal.aborted) { setError(e instanceof Error ? e.message : '상태를 확인하지 못했습니다.'); pollAgain = true }
      } finally {
        if (!stopped && pollAgain) timer = setTimeout(() => { void refresh() }, 3000)
      }
    }
    void refresh()
    return () => { stopped = true; clearTimeout(timer); request.current?.abort() }
  }, [noticeId, documentsKey, uploading, busy])

  async function prepare(toEnd = false) {
    submission.current?.abort()
    const controller = new AbortController()
    submission.current = controller
    setSubmitting(true); setError('')
    try {
      setStatus(await prepareCompanyInformation(noticeId, controller.signal, toEnd))
    } catch (e) {
      if (!controller.signal.aborted) setError(e instanceof Error ? e.message : '회사정보를 준비하지 못했습니다.')
    } finally {
      setSubmitting(false)
    }
  }

  async function stop() {
    submission.current?.abort()
    const controller = new AbortController()
    submission.current = controller
    setSubmitting(true); setError('')
    try {
      setStatus(await stopCompanyInformation(noticeId, controller.signal))
    } catch (e) {
      if (!controller.signal.aborted) setError(e instanceof Error ? e.message : '중지하지 못했습니다.')
    } finally {
      setSubmitting(false)
    }
  }

  // Files were only added after the A was built: drafts keep using it, the new files are not in it yet.
  const addedOnly = !!status?.stale && !!status?.readyForDraft && !!status?.unreflectedUploads?.length

  return <section className="company-information-panel" aria-label="회사정보 준비">
    <div>
      <strong>{status?.stale && !addedOnly ? '자료가 변경되었습니다. 회사정보를 다시 준비해 주세요.' : labels[status?.status ?? 'not_created']}</strong>
      <p>현재 업로드한 자료로 이 공고에 사용할 회사정보를 준비합니다.</p>
      {status && status.status !== 'not_created' && <div className="company-information-progress">
        <div className="company-information-progress-label">
          <span>{untilComplete ? `끝까지 생성 ${status.untilComplete?.round}/${status.untilComplete?.maxRounds}회차 · ` : ''}{progressLabel}{status.progress?.total ? ` (${status.progress.completed_requirements !== undefined ? '판정 완료 ' : ''}${status.progress.completed ?? 0}/${status.progress.total})` : ''}</span>
          <span>{percent === undefined ? '진행 중' : `${percent}%`}</span>
        </div>
        <progress max={100} value={percent} aria-label="회사정보 준비 진행률"
          aria-valuetext={percent === undefined ? progressLabel : `${progressLabel}, ${percent}%`} />
        <small>{busy ? '단계 기준 진행률' : '작업 종료 상태이며, 내용 검증 완료율이 아닙니다.'}</small>
        {status.status === 'queued' && status.queue && <small role="status">{status.queue.ahead + status.queue.running
          ? `대기 중 · 앞에 작업 ${status.queue.ahead + status.queue.running}개${status.queue.running ? ` (${status.queue.running}개 진행 중)` : ''} · 최대 약 ${status.queue.waitMinutes}분`
          : '대기 중 · 곧 시작합니다'}</small>}
        {status.progress?.processed_batches !== undefined && <small>원문 묶음 처리 {status.progress.processed_batches}개 · 현재 확인된 검사 대상 {status.progress.known_batches ?? 0}개</small>}
      </div>}
      {status?.verificationCounts ? <small>저장된 원문 {status.unitCount}개 · 검증된 근거 {status.verificationCounts.verified}개 · 미검증 후보 {status.verificationCounts.pending}개 · 제외 {status.verificationCounts.rejected}개</small> : status?.unitCount ? <small>저장된 정보 {status.unitCount}개</small> : null}
      {addedOnly && <p>새로 올린 파일({status?.unreflectedUploads?.join(', ')})은 회사정보에 아직 반영되지 않았습니다. 초안에는 기존 회사정보가 사용되며, 반영하려면 회사정보를 다시 준비해 주세요.</p>}
      {status?.readyForDraft && status.status !== 'failed' && (!status.stale || addedOnly) && <p className="company-information-ready">초안 작성에 사용할 수 있습니다.
        {status.verificationCounts?.pending ? ' 미검증 후보는 자동 초안 검색에서 제외됩니다.' : status.missingInformation?.length ? ' 부족한 정보는 초안 작성 시 별도로 확인합니다.' : ''}</p>}
      {counts && counts.total > 0 && <small>저장된 결과: 공고 요구사항 {counts.total}개 중 {counts.total - counts.unchecked}개 확인{counts.unchecked ? ` · 시간 한도로 미확인 ${counts.unchecked}개` : ''}</small>}
      {busy && status?.readyForDraft && <p>지금 초안을 작성하면 마지막으로 저장된 결과가 사용됩니다.</p>}
      {!!status?.reviewItems?.length && <p>미확인 항목 {status.reviewItems.length}개가 있습니다. 회사 자료에 정보가 없다는 뜻은 아닙니다.</p>}
      {busy && <p role="status">{untilComplete
        ? '끝까지 생성 중입니다. 10분 단위로 저장하며 남은 항목을 이어서 확인합니다. 이 화면을 닫거나 중지하면 진행 중인 회차까지만 저장하고 멈춥니다.'
        : '공고 관련 원문 검색 및 요구사항 검증 중입니다. 이 화면을 닫아도 이번 회차(최대 10분)는 끝까지 진행됩니다.'}</p>}
      {stopNote && <p>{stopNote}</p>}
      {savedDuringRun && <div className="company-information-result-actions">
        <Button className="explorer-button" onClick={() => { void showResult(savedDuringRun) }} disabled={loadingResult}>
          {loadingResult ? '불러오는 중…' : '저장된 결과 보기'}
        </Button>
      </div>}
      {status?.error && <p>{status.error}</p>}
      {status?.partialResultAvailable && status.resultDocumentId && <div className="company-information-incomplete" role="status">
        <p>처리 종료 시점까지의 결과입니다. 미검증 후보가 포함될 수 있으며, 완성된 문서로 취급하지 않습니다.</p>
        <div className="company-information-result-actions">
          <Button className="explorer-button" onClick={() => { void showResult(status.resultDocumentId) }} disabled={loadingResult}>
            {loadingResult ? '불러오는 중…' : '미완성 문서 내용 보기'}
          </Button>
          <a href={companyInformationResultUrl(noticeId, status.resultDocumentId) + '.md'}>미완성 문서 다운로드</a>
        </div>
      </div>}
      {status?.status === 'ready' && status.resultDocumentId && <div className="company-information-result-actions">
        <Button className="explorer-button" onClick={() => { void showResult(status.resultDocumentId) }} disabled={loadingResult}>
          {loadingResult ? '불러오는 중…' : '문서 내용 보기'}
        </Button>
        <a href={companyInformationResultUrl(noticeId, status.resultDocumentId) + '.md'}>문서 다운로드</a>
      </div>}
      {processingDocuments > 0 && <p role="status">업로드한 문서 {processingDocuments}개를 분석하고 있습니다. 분석이 끝나면 회사정보를 준비할 수 있어요.</p>}
      {failedDocuments > 0 && <p>처리에 실패한 문서가 {failedDocuments}개 있습니다. 삭제하거나 다시 올린 뒤 준비해 주세요.</p>}
      {error && <p role="alert">{error}</p>}
    </div>
    <div className="company-information-result-actions">
      <Button className="explorer-button filled" onClick={() => { void prepare() }}
        disabled={uploading || documentsNotReady || documents.length === 0 || submitting || (busy && !status?.stale) || !status}>
        {submitting || (busy && !status?.stale) ? '회사정보 준비 중…' : status?.status === 'ready' || status?.stale ? '회사정보 다시 준비' : status?.status === 'needs_review' ? '이어서 준비 (10분)' : '회사정보 준비 (10분)'}
      </Button>
      {untilComplete
        ? <Button className="explorer-button" onClick={() => { void stop() }} disabled={submitting}>중지</Button>
        : <Button className="explorer-button" onClick={() => { void prepare(true) }}
            disabled={uploading || documentsNotReady || documents.length === 0 || submitting || !status || (status.status === 'ready' && !status.stale)}>
            끝까지 생성
          </Button>}
    </div>
    {viewerLabel && result && <div className="company-information-result chat-markdown" role="document" aria-label={viewerLabel}>
      <Markdown remarkPlugins={[remarkGfm]} skipHtml
        components={{ a: ({ children, href }) => <a href={href} target="_blank" rel="noopener noreferrer">{children}</a> }}
      >{result.content}</Markdown>
    </div>}
  </section>
}
