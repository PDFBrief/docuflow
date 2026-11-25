import type { Doc } from '../../types/workspace'
import { Icon } from '../../components/common/Icon'

export function GeneratedDocumentList({ documents, drafts = true }: { documents: Doc[]; drafts?: boolean }) {
  return <section className="generated-document-section" aria-label={drafts ? '작성된 초안' : '기타 생성 문서'}>
    <div className="files-header"><h3>{drafts ? '작성된 초안' : '기타 생성 문서'} <span>{documents.length}</span></h3></div>
    {documents.length === 0 ? <p className="generated-document-empty">에이전트가 초안을 작성하면 여기에 표시돼요.</p> : documents.map(doc => <div className="generated-document-card" key={doc.id}>
      <Icon name="file" size={22} />
      <div><strong>{doc.name}</strong><small>{new Date(doc.createdAt).toLocaleString('ko-KR')} · {doc.size}{doc.versionNumber > 1 ? ` · 버전 ${doc.versionNumber}` : ''}</small></div>
      <span className="generated-document-badge">{drafts ? 'AI 작성 초안' : '시스템 생성'}</span>
      <a href={doc.downloadUrl} className="generated-document-download"><Icon name="download" size={15} />다운로드</a>
    </div>)}
    {drafts && documents.length > 0 && <p className="generated-document-empty">내용 수정은 오른쪽 에이전트에 요청해 주세요. 초안은 자동 분류 대상에서 제외돼요.</p>}
  </section>
}
