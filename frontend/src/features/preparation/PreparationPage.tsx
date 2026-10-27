import type { Doc, Notice } from '../../types/workspace'
import { Button } from '../../components/common/Button'
import { Icon } from '../../components/common/Icon'
import { Panel } from '../../components/common/Panel'
import { CategoryPanel } from './CategoryPanel'
import { DocumentList } from './DocumentList'
import { DocumentUpload } from './DocumentUpload'
import { PreparationSteps } from './PreparationSteps'

type PreparationPageProps = {
  notice: Notice
  selectedFileId?: number | null
  documents: Doc[]
  categories: string[]
  onBack: () => void
  onFilesSelected: (files: FileList | null) => void
  onCategoryChange: (id: number, category: string) => void
  onRemoveDocument: (id: number) => void
  onAddCategory: (category: string) => void
  onRemoveCategory: (category: string) => void
}

export function PreparationPage({
  notice: active,
  documents,
  selectedFileId,
  categories,
  onBack,
  onFilesSelected,
  onCategoryChange,
  onRemoveDocument,
  onAddCategory,
  onRemoveCategory,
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
      <div className="detail-grid">
        <div>
          <Panel
            title="관련 서류 업로드"
            action={<span>공고별로 안전하게 정리</span>}
            description="이 공고에 사용할 신청서와 증빙자료를 한곳에 모아보세요."
          >
            <DocumentUpload onFilesSelected={onFilesSelected} />
            <DocumentList
              selectedFileId={selectedFileId}
              documents={documents}
              categories={categories}
              onCategoryChange={onCategoryChange}
              onRemove={onRemoveDocument}
            />
            <div className="panel-footer">
              <span>자동분류 기능은 연결 준비 중이에요.</span>
              <Button className="primary" disabled>
                AI 분류 시작
                <Icon name="arrow" size={17} />
              </Button>
            </div>
          </Panel>
        </div>
        <div className="right-column">
          <CategoryPanel
            categories={categories}
            documents={documents}
            onAdd={onAddCategory}
            onRemove={onRemoveCategory}
          />
          <section className="tip-card">
            <span>✧</span>
            <h3>정리는 간단하게, 확인은 꼼꼼하게</h3>
            <p>
              AI가 문서 내용을 읽고 분류하면, 결과를 확인한 뒤 폴더별 ZIP으로
              내려받을 수 있어요.
            </p>
            <small>
              현재는 파일 추가와 수동 분류를 체험할 수 있는 화면입니다.
            </small>
          </section>
        </div>
      </div>
    </>
  )
}
