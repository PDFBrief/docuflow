import type { Doc } from '../../types/workspace'
import { Button } from '../../components/common/Button'
import { Icon } from '../../components/common/Icon'

type DocumentListProps = {
  selectedFileId?: number | null
  documents: Doc[]
  categories: string[]
  onCategoryChange: (id: number, category: string) => void
  onRemove: (id: number) => void
}

export function DocumentList({
  documents,
  selectedFileId,
  categories,
  onCategoryChange,
  onRemove,
}: DocumentListProps) {
  return (
    <>
      <div className="files-header">
        <h3>
          업로드 파일 <span>{documents.length}</span>
        </h3>
        <span>현재 화면에서만 보관됩니다</span>
      </div>
      {documents.length === 0 ? (
        <div className="empty-files">
          <Icon name="file" size={27} />
          <p>아직 추가한 파일이 없어요.</p>
          <small>위에서 파일을 추가하면 여기에 표시됩니다.</small>
        </div>
      ) : (
        <div className="file-list">
          {documents.map((doc) => (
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
                <strong>{doc.name}</strong>
                <small>{doc.size}</small>
              </div>
              <select
                aria-label={doc.name + ' 분류'}
                value={doc.category}
                onChange={(e) => onCategoryChange(doc.id, e.target.value)}
              >
                <option>미분류</option>
                {categories.map((category) => (
                  <option key={category}>{category}</option>
                ))}
              </select>
              <Button
                className="icon-button"
                aria-label={doc.name + ' 삭제'}
                onClick={() => onRemove(doc.id)}
              >
                <Icon name="close" size={16} />
              </Button>
            </div>
          ))}
        </div>
      )}
    </>
  )
}
