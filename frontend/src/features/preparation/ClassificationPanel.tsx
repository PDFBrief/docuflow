import { useEffect, useState } from 'react'
import type { Doc } from '../../types/workspace'
import { fetchClassification, updateClassification, retryClassification, editClassification } from '../../services/preparations'
import type { ClassificationCategory, ClassificationView } from '../../services/preparations'

const statusText: Record<string, string> = { paused: '분류 일시 중지', queued: '분류 대기', running: '분류 중', completed: '분류 완료', needs_review: '일부 분류 확인 필요', failed: '분류 실패', waiting_text: '문서 분석 대기' }

export function ClassificationPanel({ noticeId, documents, onResult }: {
  noticeId: string; documents: Doc[]; onResult: (value: ClassificationView) => void
}) {
  const [value, setValue] = useState<ClassificationView | null>(null)
  const [categories, setCategories] = useState<ClassificationCategory[]>([])
  const [editing, setEditing] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const fileKey = documents.map(d => d.versionId).join(',')
  useEffect(() => {
    const controller = new AbortController()
    let timer: ReturnType<typeof setTimeout>
    const poll = async () => {
      try {
        const result = await fetchClassification(noticeId, controller.signal)
        if (controller.signal.aborted) return
        setValue(result); onResult(result); setError('')
        timer = setTimeout(poll, result.enabled ? 5000 : 15000)
      } catch (e) {
        if (!controller.signal.aborted) { setError(e instanceof Error ? e.message : '분류 상태 조회 실패'); timer = setTimeout(poll, 15000) }
      }
    }
    void poll()
    return () => { controller.abort(); clearTimeout(timer) }
  }, [noticeId, fileKey, onResult])

  const apply = async (operation: () => Promise<ClassificationView>) => {
    setBusy(true); setError('')
    try { const result = await operation(); setValue(result); onResult(result) }
    catch (e) { setError(e instanceof Error ? e.message : '분류 설정 저장 실패') }
    finally { setBusy(false) }
  }
  const completed = value?.items.filter(i => ['completed', 'needs_review'].includes(i.status)).length ?? 0
  const review = value?.items.filter(i => i.status === 'needs_review').length ?? 0
  return <section className="classification-panel" aria-label="자동 문서 분류">
    <div className="classification-heading">
      <div><strong>자동 문서 분류</strong><p>이 공고의 내 파일을 내용에 따라 정리해요. 원본과 문서 작성에는 영향을 주지 않아요.</p></div>
      <button type="button" role="switch" aria-checked={value?.enabled ?? false} aria-label="이 공고 자동 문서 분류"
        className={`classification-switch ${value?.enabled ? 'is-on' : ''}`} disabled={!value || busy}
        onClick={() => value && void apply(() => updateClassification(noticeId, !value.enabled, value.categories))}>
        <span />{value?.enabled ? 'ON' : 'OFF'}
      </button>
    </div>
    {error && <p role="alert">{error}</p>}
    {value && <>
      <div className="classification-actions">
        <span>{value.enabled ? `${completed}/${value.items.length}개 파일 처리 완료${review ? ` · ${review}개 확인 필요` : ''}` : '자동 분류 꺼짐 · 기존 결과는 보관됩니다.'}</span>
        <button type="button" disabled={busy} onClick={() => { setCategories(value.categories.map(c => ({ ...c }))); setEditing(!editing) }}>분류 기준 {editing ? '닫기' : '설정'}</button>
        {value.enabled && value.items.some(i => ['failed', 'needs_review'].includes(i.status)) && <button type="button" disabled={busy} onClick={() => void apply(() => retryClassification(noticeId))}>실패·확인 필요 부분 재시도</button>}
      </div>
      {value.enabled && value.items.some(i => !['completed', 'needs_review', 'failed'].includes(i.status)) && <progress aria-label="문서 분류 진행률" value={completed} max={Math.max(1, value.items.length)} />}
      {editing && <div className="classification-editor">
        <p>위에서부터 대표 태그 우선순위를 적용해요. 한 파일에 여러 태그가 붙을 수 있어요.</p>
        {categories.map((category, index) => <div className="classification-category" key={index}>
          <input aria-label={`분류 ${index + 1} 이름`} value={category.name} maxLength={60} placeholder="분류 이름" onChange={e => setCategories(categories.map((c, i) => i === index ? { ...c, name: e.target.value } : c))} />
          <input aria-label={`분류 ${index + 1} 설명`} value={category.description} maxLength={300} placeholder="이 분류에 들어갈 내용" onChange={e => setCategories(categories.map((c, i) => i === index ? { ...c, description: e.target.value } : c))} />
          <button type="button" onClick={() => setCategories(categories.filter((_, i) => i !== index))}>삭제</button>
        </div>)}
        <button type="button" disabled={categories.length >= 20} onClick={() => setCategories([...categories, { name: '', description: '' }])}>분류 추가</button>
        <button type="button" disabled={busy || !categories.length} onClick={() => void apply(async () => { const r = await updateClassification(noticeId, value.enabled, categories); setEditing(false); return r })}>기준 저장</button>
        <small>기준을 변경하면 ON 상태에서 다시 분류합니다.</small>
      </div>}
      {value.items.filter(i => i.paragraphs.length > 0 || i.status === 'failed').map(item => <details key={item.documentId} className="classification-detail">
        <summary>{documents.find(d => d.id === item.documentId)?.name ?? item.documentName} · {statusText[item.status]}{item.tags.length ? ` · ${item.tags.join(', ')}` : ''}</summary>
        {item.error && <p role="alert">분류 처리 실패 ({item.error}). 기존 문서 기능은 계속 이용할 수 있어요.</p>}
        {item.paragraphs.map(p => <div className="classification-paragraph" key={p.id}>
          <p>{p.page ? `${p.page}쪽 · ` : ''}{p.needs_review ? '모델 응답을 확인하지 못했습니다. 태그를 직접 선택하거나 재시도해 주세요.' : p.quote || '분류 근거 없음'} {p.reviewed && '· 사용자 수정'}</p>
          <div>{value.categories.map(c => <label key={c.name}><input type="checkbox" checked={p.labels.includes(c.name)} disabled={busy || !['completed', 'needs_review'].includes(item.status)} onChange={e => void apply(() => editClassification(noticeId, item.documentId, p.id, e.target.checked ? [...p.labels, c.name] : p.labels.filter(l => l !== c.name)))} />{c.name}</label>)}</div>
        </div>)}
      </details>)}
    </>}
  </section>
}
