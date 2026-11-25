import { useRef, useState, useCallback } from 'react'
import { ClassificationPanel } from './ClassificationPanel'
import type { ClassificationView } from '../../services/preparations'
import type { CSSProperties } from 'react'
import type { Doc, Notice } from '../../types/workspace'
import { Button } from '../../components/common/Button'
import { Icon } from '../../components/common/Icon'
import { Panel } from '../../components/common/Panel'
import { AgentChatPanel } from '../agent/AgentChatPanel'
import { CompanyInformationPanel } from './CompanyInformationPanel'
import { DocumentList } from './DocumentList'
import { GeneratedDocumentList } from './GeneratedDocumentList'
import { DocumentUpload } from './DocumentUpload'
import { PreparationSteps } from './PreparationSteps'
import { useDocumentProcessing } from './useDocumentProcessing'
import { NoticeDetails } from '../notices/NoticeDetails'

type PreparationPageProps = {
  isSaved: boolean
  membershipLoading: boolean
  saving: boolean
  removing: boolean
  onSave: () => void
  onRemoveNotice: () => void
  uploading: boolean
  notice: Notice
  selectedFileId?: string | null
  documents: Doc[]
  onBack: () => void
  onFilesSelected: (files: FileList | null) => void
  onRemoveDocument: (id: string) => Promise<void> | void
  onDocumentsChanged?: () => void
}

export function PreparationPage({
  isSaved,
  membershipLoading,
  saving,
  removing,
  onSave,
  onRemoveNotice,
  uploading,
  notice: active,
  documents,
  selectedFileId,
  onBack,
  onFilesSelected,
  onRemoveDocument,
  onDocumentsChanged,
}: PreparationPageProps) {
  const grid = useRef<HTMLDivElement>(null)
  const uploadedDocuments = documents.filter(doc => !doc.sourceType || doc.sourceType === 'user_upload')
  const drafts = documents.filter(doc => doc.sourceType === 'generated' && doc.draftId)
  const otherGenerated = documents.filter(doc => doc.sourceType === 'generated' && !doc.draftId)
  const processing = useDocumentProcessing(uploadedDocuments)
  const [classification, setClassification] = useState<{ noticeId: string; value: ClassificationView } | null>(null)
  const onClassification = useCallback((value: ClassificationView) => setClassification({ noticeId: active.id, value }), [active.id])
  const [detailRatio, setDetailRatio] = useState(() => {
    try {
      const saved = Number(localStorage.getItem('docuflow.detailRatio'))
      return saved >= 30 && saved <= 70 ? saved : 62
    } catch { return 62 }
  })
  const [resizing, setResizing] = useState(false)
  const saveRatio = (value: number) => {
    try { localStorage.setItem('docuflow.detailRatio', String(value)) } catch { /* Layout works without storage. */ }
  }
  const clampRatio = (value: number) => {
    const width = (grid.current?.getBoundingClientRect().width ?? 1000) - 12
    const minimum = Math.min(50, Math.max(30, 320 / Math.max(1, width) * 100))
    return Math.min(100 - minimum, Math.max(minimum, value))
  }
  return (
    <>
      <Button className="back-button" onClick={onBack}>
        <Icon name="back" size={16} />공고 목록으로
      </Button>
      <div className="detail-heading">
        <div>
          <div className="tags">
            <span className="tag teal">{active.field}</span>
            <span className="tag">{active.area}</span>
            <span className="deadline">{active.days}</span>
          </div>
          <h1>{active.title}</h1>
          <p>
            {active.agency} <span className="dot-separator">·</span>{' '}
            {active.period}
          </p>
        </div>
        {isSaved && <div className="preparation-membership-actions">
          <span className="status-badge">서류 준비 중</span>
          <Button className="remove-preparation-button" onClick={onRemoveNotice} disabled={removing || uploading}>
            <Icon name="close" size={14} />{removing ? '삭제 중…' : '준비 목록에서 삭제'}
          </Button>
          <small>파일과 대화는 보관되며 다시 담으면 복원돼요.</small>
        </div>}
      </div>
      {isSaved && <PreparationSteps />}
      <div ref={grid} className={isSaved ? `detail-grid preparation-agent-grid${resizing ? ' is-resizing' : ''}` : "notice-preview-layout"}
        style={isSaved ? { '--detail-ratio': `${detailRatio}%` } as CSSProperties : undefined}>
        <div className="preparation-content-column">
          <NoticeDetails notice={active} />
          {isSaved ? <Panel
            title="관련 서류 업로드"
            action={<span>공고별로 안전하게 정리</span>}
            description="이 공고에 사용할 신청서와 증빙자료를 한곳에 모아보세요."
          >
            <DocumentUpload uploading={uploading} onFilesSelected={onFilesSelected} />
            <ClassificationPanel key={`classification:${active.id}`} noticeId={active.id} documents={uploadedDocuments} onResult={onClassification} />
            <DocumentList
              selectedFileId={selectedFileId}
              documents={uploadedDocuments}
              onRemove={onRemoveDocument}
              processing={processing.view}
              classification={classification?.noticeId === active.id ? classification.value : undefined}
            />
            <GeneratedDocumentList documents={drafts} onRemove={onRemoveDocument} />
            {otherGenerated.length > 0 && <GeneratedDocumentList documents={otherGenerated} drafts={false} onRemove={onRemoveDocument} />}
            <CompanyInformationPanel key={`company-information:${active.id}`} noticeId={active.id} documents={uploadedDocuments} uploading={uploading}
              processingDocuments={processing.processing} failedDocuments={processing.failed} />
          </Panel> : <section className="notice-save-prompt" aria-label="공고 준비 시작">
            <span className="notice-save-symbol"><Icon name="folder" size={24} /></span>
            <div><h2>이 공고의 신청을 준비해 보세요</h2><p>준비 목록에 담으면 서류 업로드와 공고별 에이전트를 사용할 수 있어요.</p></div>
            <Button className="explorer-button filled" onClick={onSave} disabled={saving || membershipLoading}>
              <Icon name="plus" size={15} />{membershipLoading ? '목록 확인 중…' : saving ? '담는 중…' : '준비 목록에 담기'}
            </Button>
          </section>}
        </div>
        {isSaved && <>
          <div className="preparation-resizer" role="separator" tabIndex={0}
            aria-label="상세정보와 에이전트 너비 조절" aria-orientation="vertical"
            aria-valuemin={30} aria-valuemax={70} aria-valuenow={Math.round(detailRatio)}
            aria-valuetext={`상세정보 ${Math.round(detailRatio)}%, 에이전트 ${Math.round(100 - detailRatio)}%`}
            title="드래그 또는 방향키로 너비 조절 · 두 번 클릭하면 초기화"
            onPointerDown={(event) => {
              if (event.button !== 0) return
              event.preventDefault()
              event.currentTarget.focus()
              event.currentTarget.setPointerCapture(event.pointerId)
              setResizing(true)
            }}
            onPointerMove={(event) => {
              if (!event.currentTarget.hasPointerCapture(event.pointerId)) return
              const rect = grid.current?.getBoundingClientRect()
              if (rect) setDetailRatio(clampRatio((event.clientX - rect.left - 6) / (rect.width - 12) * 100))
            }}
            onPointerUp={(event) => {
              if (event.currentTarget.hasPointerCapture(event.pointerId)) event.currentTarget.releasePointerCapture(event.pointerId)
              setResizing(false)
              saveRatio(detailRatio)
            }}
            onLostPointerCapture={() => setResizing(false)}
            onPointerCancel={() => setResizing(false)}
            onDoubleClick={() => { setDetailRatio(62); saveRatio(62) }}
            onKeyDown={(event) => {
              if (!['ArrowLeft', 'ArrowRight', 'Home'].includes(event.key)) return
              event.preventDefault()
              const value = event.key === 'Home' ? 62 : clampRatio(detailRatio + (event.key === 'ArrowLeft' ? -2 : 2))
              setDetailRatio(value)
              saveRatio(value)
            }}><span /></div>
          <AgentChatPanel key={active.id} notice={active} onDocumentsChanged={onDocumentsChanged} />
        </>}
      </div>
    </>
  )
}
