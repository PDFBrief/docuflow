import { useState } from 'react'
import { Button } from '../../components/common/Button'

type Result = { columns: string[]; rows: (string | null)[][]; row_count: number; limited: boolean; clipped: boolean; elapsed_ms: number; max_rows: number }
const examples = [
  { label: '다운로드 실패 문서', sql: "SELECT name, source_type, download_status, created_at\nFROM documents\nWHERE deleted_at IS NULL AND download_status = 'failed'\nORDER BY created_at DESC\nLIMIT 100;" },
  { label: '문서 종류별 개수', sql: "SELECT source_type, count(*) AS document_count\nFROM documents\nWHERE deleted_at IS NULL\nGROUP BY source_type\nORDER BY document_count DESC;" },
  { label: '공고와 첨부문서', sql: "SELECT a.title, d.name, d.download_status, d.created_at\nFROM announcements a\nJOIN documents d ON d.announcement_id = a.id\nWHERE d.deleted_at IS NULL\nORDER BY d.created_at DESC\nLIMIT 100;" },
  { label: '유저 목록', sql: "SELECT id, username, is_admin, is_active, created_at\nFROM users\nORDER BY created_at DESC;" },
]

export function SqlConsole() {
  const [query, setQuery] = useState(examples[0].sql)
  const [result, setResult] = useState<Result | null>(null)
  const [error, setError] = useState('')
  const [running, setRunning] = useState(false)
  const execute = async () => {
    if (running || !query.trim()) return
    setRunning(true); setError(''); setResult(null)
    try {
      const response = await fetch('/api/admin/sql', { method: 'POST', credentials: 'include', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ sql: query }) })
      const data = await response.json().catch(() => null)
      if (!response.ok) throw new Error(typeof data?.detail === 'string' ? data.detail : 'SQL을 실행하지 못했습니다.')
      setResult(data)
    } catch (reason) { setError(reason instanceof Error ? reason.message : 'SQL을 실행하지 못했습니다.') }
    finally { setRunning(false) }
  }
  return <section className="admin-panel sql-console" aria-busy={running}>
    <h2>SQL 조회</h2>
    <p>SELECT와 WITH로 조회하거나 여러 테이블을 JOIN할 수 있습니다. 테이블명은 DB 테이블 탭에서 확인하세요.</p>
    <p>조회 전용 · 실행 시간 5초 · 최대 500행 / 64열 · 인증 정보 제외</p>
    <div className="sql-examples">{examples.map((example) => <Button key={example.label} className="explorer-button" disabled={running} onClick={() => { setQuery(example.sql); setResult(null); setError('') }}>{example.label}</Button>)}</div>
    <form onSubmit={(event) => { event.preventDefault(); void execute() }}>
      <label htmlFor="admin-sql">SQL 입력</label>
      <textarea id="admin-sql" value={query} onChange={(event) => setQuery(event.target.value)} maxLength={10000} spellCheck={false} disabled={running} onKeyDown={(event) => { if ((event.ctrlKey || event.metaKey) && event.key === 'Enter') { event.preventDefault(); void execute() } }} />
      <div className="admin-actions"><Button className="explorer-button filled" type="submit" disabled={running || !query.trim()}>{running ? '조회 중…' : '실행'}</Button><span>Ctrl + Enter로 실행</span></div>
    </form>
    {error && <p className="admin-error" role="alert">{error}</p>}
    {result && <>
      <p role="status">{result.row_count.toLocaleString()}행 · {result.elapsed_ms.toLocaleString()}ms{result.limited ? ` · 최대 ${result.max_rows}행 또는 결과 크기 제한에 도달했습니다. 조건을 좁혀 주세요.` : ''}{result.clipped ? ' · 긴 내용은 일부만 표시합니다.' : ''}</p>
      <div className="admin-table-scroll database-scroll" tabIndex={0} role="region" aria-label="SQL 조회 결과"><table>
        <thead><tr>{result.columns.map((column, index) => <th key={index} scope="col">{column}</th>)}</tr></thead>
        <tbody>{result.rows.map((row, index) => <tr key={index}>{row.map((cell, cellIndex) => <td key={cellIndex}><div className="database-cell">{cell === null ? <span className="database-null">NULL</span> : cell === '' ? <span className="database-null">(빈 값)</span> : cell}</div></td>)}</tr>)}</tbody>
      </table></div>
      {!result.rows.length && <p className="admin-empty">조회 결과가 없습니다.</p>}
    </>}
  </section>
}
