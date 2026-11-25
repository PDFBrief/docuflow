import { useState } from 'react'
import type { Doc } from '../../types/workspace'
import { Button } from '../../components/common/Button'
import { Icon } from '../../components/common/Icon'

export function GeneratedDocumentList({ documents, drafts = true, onRemove }: { documents: Doc[]; drafts?: boolean; onRemove?: (id: string) => Promise<void> | void }) {
  // 초안 삭제는 항목·수정 이력까지 지우므로 한 번 더 확인합니다.
  const [confirming, setConfirming] = useState<string | null>(null)
  const [removing, setRemoving] = useState<string | null>(null)
  const remove = async (id: string) => {
    if (!onRemove) return
    setRemoving(id)
    try { await onRemove(id) } finally { setRemoving(null); setConfirming(null) }
  }
  return <section className="generated-document-section" aria-label={drafts ? '작성된 초안' : '기타 생성 문서'}>
    <div className="files-header"><h3>{drafts ? '작성된 초안' : '기타 생성 문서'} <span>{documents.length}</span></h3></div>
    {documents.length === 0 ? <p className="generated-document-empty">에이전트가 초안을 작성하면 여기에 표시돼요.</p> : documents.map(doc => <div className="generated-document-card" key={doc.id}>
      <Icon name="file" size={22} />
      <div><strong>{doc.name}</strong><small>{new Date(doc.createdAt).toLocaleString('ko-KR')} · {doc.size}{doc.versionNumber > 1 ? ` · 버전 ${doc.versionNumber}` : ''}</small></div>
      <span className="generated-document-badge">{drafts ? 'AI 작성 초안' : '시스템 생성'}</span>
      <a href={doc.downloadUrl} className="generated-document-download"><Icon name="download" size={15} />다운로드</a>
      {onRemove && (confirming === doc.id
        ? <span className="generated-document-confirm" role="group" aria-label={doc.name + ' 삭제 확인'}>
            <Button className="generated-document-remove danger" disabled={removing !== null} onClick={() => { void remove(doc.id) }}>
              {removing === doc.id ? '삭제 중…' : '삭제'}
            </Button>
            <Button className="generated-document-remove" disabled={removing !== null} onClick={() => setConfirming(null)}>취소</Button>
          </span>
        : <Button className="generated-document-remove" aria-label={doc.name + ' 삭제'} title={drafts ? '초안 파일과 초안 내용을 삭제' : '파일 삭제'}
            disabled={removing !== null} onClick={() => setConfirming(doc.id)}>
            <Icon name="close" size={14} />삭제
          </Button>)}
      {confirming === doc.id && drafts && <small className="generated-document-warning">삭제하면 이 초안은 에이전트에서 더 이상 수정할 수 없어요.</small>}
    </div>)}
    {drafts && documents.length > 0 && <p className="generated-document-empty">내용 수정은 오른쪽 에이전트에 요청해 주세요. 초안은 자동 분류 대상에서 제외돼요.</p>}
  </section>
}
