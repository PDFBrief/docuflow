import type { Doc, Notice } from '../../types/workspace'
import { Button } from '../../components/common/Button'
import { Icon } from '../../components/common/Icon'
import { Panel } from '../../components/common/Panel'
import { AgentChatPanel } from '../agent/AgentChatPanel'
import { DocumentList } from './DocumentList'
import { DocumentUpload } from './DocumentUpload'
import { PreparationSteps } from './PreparationSteps'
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
  onRemoveDocument: (id: string) => void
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
}: PreparationPageProps) {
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
      <div className={isSaved ? "detail-grid preparation-agent-grid" : "notice-preview-layout"}>
        <div className="preparation-content-column">
          <NoticeDetails notice={active} />
          {isSaved ? <Panel
            title="관련 서류 업로드"
            action={<span>공고별로 안전하게 정리</span>}
            description="이 공고에 사용할 신청서와 증빙자료를 한곳에 모아보세요."
          >
            <DocumentUpload uploading={uploading} onFilesSelected={onFilesSelected} />
            <DocumentList
              selectedFileId={selectedFileId}
              documents={documents}
              onRemove={onRemoveDocument}
            />
          </Panel> : <section className="notice-save-prompt" aria-label="공고 준비 시작">
            <span className="notice-save-symbol"><Icon name="folder" size={24} /></span>
            <div><h2>이 공고의 신청을 준비해 보세요</h2><p>준비 목록에 담으면 서류 업로드와 공고별 에이전트를 사용할 수 있어요.</p></div>
            <Button className="explorer-button filled" onClick={onSave} disabled={saving || membershipLoading}>
              <Icon name="plus" size={15} />{membershipLoading ? '목록 확인 중…' : saving ? '담는 중…' : '준비 목록에 담기'}
            </Button>
          </section>}
        </div>
        {isSaved && <AgentChatPanel key={active.id} notice={active} />}
      </div>
    </>
  )
}
