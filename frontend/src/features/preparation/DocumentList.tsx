import type { Doc } from '../../types/workspace'
import { Button } from '../../components/common/Button'
import { Icon } from '../../components/common/Icon'
import { queueText } from './useDocumentProcessing'
import type { ProcessingView } from './useDocumentProcessing'
import type { ClassificationView } from '../../services/preparations'

type DocumentListProps = {
  selectedFileId?: string | null
  documents: Doc[]
  onRemove: (id: string) => void
  processing?: (doc: Doc) => ProcessingView
  classification?: ClassificationView
}

function processingLabel(view: ProcessingView | undefined) {
  if (!view || view.state === 'ready') return ''
  if (view.state === 'running') return '분석·임베딩 중'
  if (view.state === 'failed') return '처리 실패 · 삭제 후 다시 올려 주세요'
  const queue = queueText(view.queue)
  return '분석 대기' + (queue ? ' · ' + queue : '')
}

export function DocumentList({
  documents,
  selectedFileId,
  onRemove,
  processing,
  classification,
}: DocumentListProps) {
  return (
    <>
      <div className="files-header">
        <h3>
          업로드 파일 <span>{documents.length}</span>
        </h3>
        <span>서버에 안전하게 저장됩니다</span>
      </div>
      {documents.length === 0 ? (
        <div className="empty-files">
          <Icon name="file" size={27} />
          <p>아직 추가한 파일이 없어요.</p>
          <small>위에서 파일을 추가하면 여기에 표시됩니다.</small>
        </div>
      ) : (
        <div className="file-list">
          {documents.map((doc) => {
            const label = processingLabel(processing?.(doc))
            return (
            <div
              className={
                'file-row' + (selectedFileId === doc.id ? ' selected' : '')
              }
              key={doc.id}
            >
              <span className="file-symbol">
                <Icon name="file" />
              </span>
              <div className="file-name">
                <a className="document-download" href={doc.downloadUrl} title="원본 다운로드"><strong>{doc.name}</strong></a>
                <small>{doc.size}{doc.versionNumber > 1 ? ' · 버전 ' + doc.versionNumber : ''}{label ? ' · ' + label : ''}</small>
              </div>
              <span className="document-category-label">{classification?.items.find(i => i.documentId === doc.id)?.tags.join(' · ') || doc.category}</span>
              <Button
                className="icon-button"
                aria-label={doc.name + ' 삭제'}
                onClick={() => onRemove(doc.id)}
              >
                <Icon name="close" size={16} />
              </Button>
            </div>
            )
          })}
        </div>
      )}
    </>
  )
}
