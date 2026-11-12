import { useEffect, useRef, useState } from 'react'
import type { Doc } from '../../types/workspace'
import { Button } from '../../components/common/Button'
import { fetchCompanyInformation, prepareCompanyInformation, fetchCompanyInformationResult, companyInformationResultUrl } from '../../services/preparations'
import type { CompanyInformationStatus, CompanyInformationResult } from '../../services/preparations'

type Props = { noticeId: string; documents: Doc[]; uploading: boolean }
const labels: Record<string, string> = {
  not_created: '회사정보를 준비해 주세요', queued: '회사정보 준비 대기 중', running: '회사정보를 준비하고 있습니다',
  ready: '회사정보 준비 완료', needs_review: '회사정보 준비 종료 · 근거 확인 필요', failed: '오류로 인해 완성되지 않은 문서입니다',
  superseded: '자료가 변경되어 다시 준비해야 합니다',
}

export function CompanyInformationPanel({ noticeId, documents, uploading }: Props) {
  const [status, setStatus] = useState<CompanyInformationStatus | null>(null)
  const [error, setError] = useState('')
  const [result, setResult] = useState<CompanyInformationResult | null>(null)
  const [loadingResultId, setLoadingResultId] = useState<string | null>(null)
  const loadingResult = loadingResultId !== null && loadingResultId === status?.resultDocumentId
  const resultRequest = useRef<AbortController | null>(null)
  useEffect(() => {
    resultRequest.current?.abort()
    return () => resultRequest.current?.abort()
  }, [noticeId, status?.id])
  async function showResult() {
    if (!status?.resultDocumentId || loadingResult) return
    const controller = new AbortController(); resultRequest.current?.abort(); resultRequest.current = controller
    setLoadingResultId(status.resultDocumentId); setError('')
    try {
      const value = await fetchCompanyInformationResult(noticeId, status.resultDocumentId, controller.signal)
      if (!controller.signal.aborted) setResult(value)
    } catch (reason) {
      if (!controller.signal.aborted) setError(reason instanceof Error ? reason.message : '미완성 결과를 불러오지 못했습니다.')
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

  async function prepare() {
    submission.current?.abort()
    const controller = new AbortController()
    submission.current = controller
    setSubmitting(true); setError('')
    try {
      setStatus(await prepareCompanyInformation(noticeId, controller.signal))
    } catch (e) {
      if (!controller.signal.aborted) setError(e instanceof Error ? e.message : '회사정보를 준비하지 못했습니다.')
    } finally {
      setSubmitting(false)
    }
  }

  return <section className="company-information-panel" aria-label="회사정보 준비">
    <div>
      <strong>{status?.stale ? '자료가 변경되었습니다. 회사정보를 다시 준비해 주세요.' : labels[status?.status ?? 'not_created']}</strong>
      <p>현재 업로드한 자료로 이 공고에 사용할 회사정보를 준비합니다.</p>
      {status && status.status !== 'not_created' && <div className="company-information-progress">
        <div className="company-information-progress-label">
          <span>{progressLabel}{status.progress?.total ? ` (${status.progress.completed_requirements !== undefined ? '판정 완료 ' : ''}${status.progress.completed ?? 0}/${status.progress.total})` : ''}</span>
          <span>{percent === undefined ? '진행 중' : `${percent}%`}</span>
        </div>
        <progress max={100} value={percent} aria-label="회사정보 준비 진행률"
          aria-valuetext={percent === undefined ? progressLabel : `${progressLabel}, ${percent}%`} />
        <small>{busy ? '단계 기준 진행률' : '작업 종료 상태이며, 내용 검증 완료율이 아닙니다.'}</small>
        {status.progress?.processed_batches !== undefined && <small>원문 묶음 처리 {status.progress.processed_batches}개 · 현재 확인된 검사 대상 {status.progress.known_batches ?? 0}개</small>}
      </div>}
      {status?.verificationCounts ? <small>저장된 원문 {status.unitCount}개 · 검증된 근거 {status.verificationCounts.verified}개 · 미검증 후보 {status.verificationCounts.pending}개 · 제외 {status.verificationCounts.rejected}개</small> : status?.unitCount ? <small>저장된 정보 {status.unitCount}개</small> : null}
      {status?.readyForDraft && status.status !== 'failed' && !status.stale && <p className="company-information-ready">초안 작성에 사용할 수 있습니다.
        {status.verificationCounts?.pending ? ' 미검증 후보는 자동 초안 검색에서 제외됩니다.' : status.missingInformation?.length ? ' 부족한 정보는 초안 작성 시 별도로 확인합니다.' : ''}</p>}
      {!!status?.reviewItems?.length && <p>미확인 항목 {status.reviewItems.length}개가 있습니다. 회사 자료에 정보가 없다는 뜻은 아닙니다.</p>}
      {busy && <p role="status">공고 관련 원문 검색 및 요구사항 검증 중입니다. 이 화면을 닫아도 작업은 계속됩니다.</p>}
      {status?.error && <p>{status.error}</p>}
      {status?.partialResultAvailable && status.resultDocumentId && <div className="company-information-incomplete" role="status">
        <p>처리 종료 시점까지의 결과입니다. 미검증 후보가 포함될 수 있으며, 완성된 문서로 취급하지 않습니다.</p>
        <div className="company-information-result-actions">
          <Button className="explorer-button" onClick={() => { void showResult() }} disabled={loadingResult}>
            {loadingResult ? '불러오는 중…' : '미완성 문서 내용 보기'}
          </Button>
          <a href={companyInformationResultUrl(noticeId, status.resultDocumentId) + '.md'}>미완성 문서 다운로드</a>
        </div>
        {result?.id === status.resultDocumentId && <pre className="company-information-result" aria-label="미완성 회사정보 문서">{result.content}</pre>}
      </div>}
      {error && <p role="alert">{error}</p>}
    </div>
    <Button className="explorer-button filled" onClick={() => { void prepare() }}
      disabled={uploading || documents.length === 0 || submitting || (busy && !status?.stale) || !status}>
      {submitting || (busy && !status?.stale) ? '회사정보 준비 중…' : status?.status === 'ready' || status?.stale ? '회사정보 다시 준비' : '회사정보 준비'}
    </Button>
  </section>
}
