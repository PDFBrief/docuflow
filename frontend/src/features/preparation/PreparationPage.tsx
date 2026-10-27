import type { Doc, Notice } from '../../types/workspace'
import { Button } from '../../components/common/Button'
import { Icon } from '../../components/common/Icon'
import { Panel } from '../../components/common/Panel'
import { AgentChatPanel } from '../agent/AgentChatPanel'
import { DocumentList } from './DocumentList'
import { DocumentUpload } from './DocumentUpload'
import { PreparationSteps } from './PreparationSteps'

type PreparationPageProps = {
  uploading: boolean
  notice: Notice
  selectedFileId?: string | null
  documents: Doc[]
  onBack: () => void
  onFilesSelected: (files: FileList | null) => void
  onRemoveDocument: (id: string) => void
}

export function PreparationPage({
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
        <Icon name="back" size={16} />내 준비 목록으로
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
        <span className="status-badge">서류 준비 중</span>
      </div>
      <PreparationSteps />
      <div className="detail-grid preparation-agent-grid">
        <div>
          <Panel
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
          </Panel>
        </div>
        <AgentChatPanel key={active.id} notice={active} />
      </div>
    </>
  )
}
