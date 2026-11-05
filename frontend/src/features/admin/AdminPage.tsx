import { useEffect, useState } from 'react'
import type { AuthState } from '../../types/auth'
import { Button } from '../../components/common/Button'
import './admin.css'
import { DatabaseTables } from './DatabaseTables'
import { SqlConsole } from './SqlConsole'

type User = { id: string; username: string; is_admin: boolean; is_active: boolean; created_at: string }
type Stats = { users: number; announcements: number; documents: number; announcement_documents: number; uploaded_documents: number; generated_documents: number }
type Document = { id: string; name: string; source_type: string; download_status: string | null; owner: string | null; announcement: string | null; created_at: string }
type Documents = { items: Document[]; total: number; page: number; page_size: number }
type DocumentSort = 'name' | 'source_type' | 'owner' | 'download_status' | 'created_at'
const documentColumns: { key: DocumentSort; label: string }[] = [
  { key: 'name', label: '문서명' }, { key: 'source_type', label: '종류' },
  { key: 'owner', label: '소유자 / 공고' }, { key: 'download_status', label: '다운로드' },
  { key: 'created_at', label: '등록일' },
]

async function request<T>(path: string, options?: RequestInit): Promise<T> {
  const response = await fetch('/api/admin/' + path, { credentials: 'include', ...options })
  if (!response.ok) {
    const data = await response.json().catch(() => null)
    throw new Error(typeof data?.detail === 'string' ? data.detail : '정보를 처리하지 못했습니다. 다시 시도해 주세요.')
  }
  return response.json()
}
const date = (value: string) => new Date(value).toLocaleString('ko-KR', { timeZone: 'Asia/Seoul' })
const source: Record<string, string> = { announcement: '공고 첨부', user_upload: '유저 업로드', generated: '생성 문서' }
const status: Record<string, string> = { pending: '대기', completed: '완료', failed: '실패' }

export function AdminPage({ auth }: { auth: AuthState }) {
  const [stats, setStats] = useState<Stats | null>(null)
  const [users, setUsers] = useState<User[]>([])
  const [documents, setDocuments] = useState<Documents | null>(null)
  const [page, setPage] = useState(1)
  const [revision, setRevision] = useState(0)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [message, setMessage] = useState('')
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [saving, setSaving] = useState(false)
  const [view, setView] = useState<'overview' | 'database' | 'sql'>('overview')
  const [documentInput, setDocumentInput] = useState('')
  const [documentQuery, setDocumentQuery] = useState('')
  const [documentSource, setDocumentSource] = useState('')
  const [documentStatus, setDocumentStatus] = useState('')
  const [documentSort, setDocumentSort] = useState<DocumentSort>('created_at')
  const [documentDirection, setDocumentDirection] = useState<'asc' | 'desc'>('desc')
  const documentsFiltered = Boolean(documentQuery || documentSource || documentStatus)
  const updateDocuments = () => { setLoading(true); setError(''); setPage(1) }
  const refresh = () => {
    setLoading(true)
    setError('')
    setRevision((value) => value + 1)
  }
  const changePage = (next: number) => {
    setLoading(true)
    setError('')
    setPage(next)
  }

  useEffect(() => {
    let active = true
    const params = new URLSearchParams({ page: String(page), q: documentQuery, source_type: documentSource, download_status: documentStatus, sort_by: documentSort, sort_dir: documentDirection })
    Promise.all([request<Stats>('stats'), request<User[]>('users'), request<Documents>(`documents?${params}`)])
      .then(([nextStats, nextUsers, nextDocuments]) => {
        if (!active) return
        setStats(nextStats); setUsers(nextUsers); setDocuments(nextDocuments)
      })
      .catch((reason: Error) => { if (active) setError(reason.message) })
      .finally(() => { if (active) setLoading(false) })
    return () => { active = false }
  }, [page, revision, documentQuery, documentSource, documentStatus, documentSort, documentDirection])

  return (
    <main className="admin-page">
      <header className="admin-heading">
        <div><p className="eyebrow">DOCUFLOW · ADMIN</p><h1>관리자 페이지</h1><p>유저 계정과 전체 공고·문서 현황을 관리하세요.</p></div>
        <div className="admin-actions"><span>{auth.user?.username}</span>
          <Button className="explorer-button" disabled={loading} onClick={refresh}>새로고침</Button>
          <Button className="explorer-button" onClick={() => { auth.logout().catch((reason: Error) => setError(reason.message)) }}>로그아웃</Button>
        </div>
      </header>
      <nav className="admin-tabs" aria-label="관리자 메뉴">
        <Button className={'explorer-button' + (view === 'overview' ? ' filled' : '')} aria-current={view === 'overview' ? 'page' : undefined} onClick={() => setView('overview')}>전체 현황 · 유저 관리</Button>
        <Button className={'explorer-button' + (view === 'database' ? ' filled' : '')} aria-current={view === 'database' ? 'page' : undefined} onClick={() => setView('database')}>DB 테이블</Button>
        <Button className={'explorer-button' + (view === 'sql' ? ' filled' : '')} aria-current={view === 'sql' ? 'page' : undefined} onClick={() => setView('sql')}>SQL 조회</Button>
      </nav>
      {view === 'database' ? <DatabaseTables /> : view === 'sql' ? <SqlConsole /> : <>
      {error && <p className="admin-error" role="alert">{error} <Button className="explorer-button" onClick={refresh}>다시 시도</Button></p>}
      {loading && <p role="status">현황을 불러오는 중…</p>}
      <section className="admin-stats" aria-label="전체 현황">
        {([
          ['전체 유저', stats?.users], ['전체 공고', stats?.announcements], ['전체 문서', stats?.documents],
          ['공고 첨부문서', stats?.announcement_documents], ['유저 업로드', stats?.uploaded_documents], ['생성 문서', stats?.generated_documents],
        ] as const).map(([label, count]) => <div className="admin-panel" key={label}><p>{label}</p><strong>{count?.toLocaleString() ?? '—'}</strong></div>)}
      </section>
      <section className="admin-panel">
        <h2>유저 생성</h2><p>아이디와 비밀번호를 입력하면 바로 로그인할 수 있는 일반 계정을 생성합니다.</p>
        <form className="admin-create" onSubmit={async (event) => {
          event.preventDefault()
          if (saving) return
          setSaving(true); setError(''); setMessage('')
          try {
            const user = await request<User>('users', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ username: username.trim(), password }) })
            setUsername(''); setPassword(''); setMessage(`${user.username} 계정을 생성했습니다.`)
            refresh()
          } catch (reason) { setError(reason instanceof Error ? reason.message : '계정을 생성하지 못했습니다.') }
          finally { setSaving(false) }
        }}>
          <label>아이디<input required maxLength={64} autoComplete="off" value={username} disabled={saving} onChange={(event) => setUsername(event.target.value)} /></label>
          <label>비밀번호<input required type="password" maxLength={1024} autoComplete="new-password" value={password} disabled={saving} onChange={(event) => setPassword(event.target.value)} /></label>
          <Button className="explorer-button filled" type="submit" disabled={saving || !username.trim()}>{saving ? '생성 중…' : '유저 생성'}</Button>
        </form>
        {message && <p className="admin-success" role="status">{message}</p>}
      </section>
      <section className="admin-panel">
        <h2>유저 목록 <small>{stats?.users.toLocaleString() ?? '—'}명</small></h2>
        <div className="admin-table-scroll"><table><thead><tr><th>아이디</th><th>권한</th><th>상태</th><th>생성일</th></tr></thead>
          <tbody>{users.map((user) => <tr key={user.id}><td>{user.username}</td><td>{user.is_admin ? '관리자' : '일반 유저'}</td><td>{user.is_active ? '활성' : '비활성'}</td><td>{date(user.created_at)}</td></tr>)}</tbody>
        </table></div>
      </section>
      <section className="admin-panel" aria-busy={loading}>
        <h2>문서 목록 <small>{documentsFiltered ? '검색 결과 ' : ''}{documents?.total.toLocaleString() ?? '—'}개</small></h2>
        <p>삭제되지 않은 전체 문서 기준입니다. 공고 첨부문서와 유저 업로드, 생성 문서를 포함합니다.</p>
        <form className="database-search" role="search" aria-label="문서 검색" onSubmit={(event) => {
          event.preventDefault(); updateDocuments(); setDocumentQuery(documentInput.trim()); setRevision((value) => value + 1)
        }}>
          <label htmlFor="admin-document-search">문서 검색</label>
          <div>
            <input id="admin-document-search" type="search" maxLength={200} placeholder="문서명, 소유자 또는 공고명 검색" value={documentInput} onChange={(event) => setDocumentInput(event.target.value)} />
            <Button className="explorer-button filled" type="submit" disabled={loading}>검색</Button>
            <Button className="explorer-button" disabled={loading} onClick={() => {
              updateDocuments(); setDocumentInput(''); setDocumentQuery(''); setDocumentSource(''); setDocumentStatus(''); setDocumentSort('created_at'); setDocumentDirection('desc'); setRevision((value) => value + 1)
            }}>초기화</Button>
          </div>
        </form>
        <div className="database-controls">
          <label>문서 종류<select value={documentSource} onChange={(event) => { updateDocuments(); setDocumentSource(event.target.value) }}>
            <option value="">전체 종류</option>{Object.entries(source).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
          </select></label>
          <label>다운로드 상태<select value={documentStatus} onChange={(event) => { updateDocuments(); setDocumentStatus(event.target.value) }}>
            <option value="">전체 상태</option>{Object.entries(status).map(([value, label]) => <option key={value} value={value}>{label}</option>)}<option value="none">해당 없음</option>
          </select></label>
        </div>
        <p>컬럼 제목을 클릭하면 오름차순·내림차순으로 정렬합니다.</p>
        <div className="admin-table-scroll"><table><thead><tr>{documentColumns.map((column) => <th key={column.key} scope="col" aria-sort={documentSort === column.key ? (documentDirection === 'asc' ? 'ascending' : 'descending') : undefined}>
          <Button className="database-sort" disabled={loading} aria-label={`${column.label} ${documentSort === column.key && documentDirection === 'asc' ? '내림차순' : '오름차순'} 정렬`} onClick={() => {
            updateDocuments(); setDocumentSort(column.key); setDocumentDirection(documentSort === column.key && documentDirection === 'asc' ? 'desc' : 'asc')
          }}>{column.label} <span aria-hidden="true">{documentSort === column.key ? (documentDirection === 'asc' ? '↑' : '↓') : '↕'}</span></Button>
        </th>)}</tr></thead>
          <tbody>{documents?.items.map((doc) => <tr key={doc.id}><td>{doc.name}</td><td>{source[doc.source_type] ?? doc.source_type}</td><td>{doc.owner ?? doc.announcement ?? '—'}</td><td>{doc.download_status ? status[doc.download_status] ?? doc.download_status : '—'}</td><td>{date(doc.created_at)}</td></tr>)}</tbody>
        </table></div>
        {!loading && documents?.total === 0 && <p className="admin-empty">{documentsFiltered ? '조건에 맞는 문서가 없습니다.' : '등록된 문서가 없습니다.'}</p>}
        <nav className="pagination" aria-label="관리자 문서 페이지">
          <Button className="page-button" disabled={loading || page <= 1} onClick={() => changePage(page - 1)}>이전</Button>
          <span>{documents?.page ?? page} / {Math.max(1, Math.ceil((documents?.total ?? 0) / 20))}</span>
          <Button className="page-button" disabled={loading || !documents || page * 20 >= documents.total} onClick={() => changePage(page + 1)}>다음</Button>
        </nav>
      </section>
      </>}
    </main>
  )
}
