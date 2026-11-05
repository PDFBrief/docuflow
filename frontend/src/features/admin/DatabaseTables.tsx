import { useEffect, useState } from 'react'
import { Button } from '../../components/common/Button'

type Table = { name: string }
type TableData = {
  name: string
  columns: { name: string; data_type: string; nullable: boolean; hidden: boolean; sortable: boolean }[]
  items: Record<string, string | null>[]
  total: number
  page: number
  page_size: number
  cell_limit: number
}

async function read<T>(path: string, signal: AbortSignal): Promise<T> {
  const response = await fetch('/api/admin/tables' + path, { credentials: 'include', signal })
  if (!response.ok) {
    const data = await response.json().catch(() => null)
    throw new Error(typeof data?.detail === 'string' ? data.detail : '테이블을 불러오지 못했습니다.')
  }
  return response.json()
}

export function DatabaseTables() {
  const [tables, setTables] = useState<Table[]>([])
  const [selected, setSelected] = useState('')
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useState(20)
  const [data, setData] = useState<TableData | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [revision, setRevision] = useState(0)
  const [searchInput, setSearchInput] = useState('')
  const [query, setQuery] = useState('')
  const [sortBy, setSortBy] = useState('')
  const [sortDir, setSortDir] = useState<'asc' | 'desc'>('asc')

  useEffect(() => {
    const controller = new AbortController()
    read<Table[]>('', controller.signal)
      .then((items) => {
        if (controller.signal.aborted) return
        setTables(items)
        setSelected((value) => value || items[0]?.name || '')
        if (!items.length) setLoading(false)
      })
      .catch((reason: Error) => {
        if (!controller.signal.aborted) { setError(reason.message); setLoading(false) }
      })
    return () => controller.abort()
  }, [revision])

  useEffect(() => {
    if (!selected) return
    const controller = new AbortController()
    read<TableData>(`/${encodeURIComponent(selected)}?page=${page}&page_size=${pageSize}&q=${encodeURIComponent(query)}&sort_by=${encodeURIComponent(sortBy)}&sort_dir=${sortDir}`, controller.signal)
      .then((result) => { if (!controller.signal.aborted) setData(result) })
      .catch((reason: Error) => { if (!controller.signal.aborted) setError(reason.message) })
      .finally(() => { if (!controller.signal.aborted) setLoading(false) })
    return () => controller.abort()
  }, [selected, page, pageSize, revision, query, sortBy, sortDir])

  const navigate = (next: number) => { setLoading(true); setError(''); setData(null); setPage(next) }
  return (
    <section className="admin-panel database-panel">
      <div className="database-heading"><div><h2>DB 테이블</h2><p>테이블을 선택해 저장된 데이터를 조회하세요.</p></div>
        <Button className="explorer-button" disabled={loading} onClick={() => { setLoading(true); setError(''); setData(null); setRevision((value) => value + 1) }}>새로고침</Button>
      </div>
      <div className="database-controls">
        <label>테이블<select value={selected} disabled={!tables.length} onChange={(event) => {
          setLoading(true); setError(''); setData(null); setPage(1); setSelected(event.target.value)
          setSearchInput(''); setQuery('')
          setSortBy(''); setSortDir('asc')
        }}>{tables.map((table) => <option key={table.name} value={table.name}>{table.name}</option>)}</select></label>
        <label>표시 행 수<select value={pageSize} onChange={(event) => { setLoading(true); setError(''); setData(null); setPage(1); setPageSize(Number(event.target.value)) }}>
          {[20, 50, 100].map((size) => <option key={size} value={size}>{size}개</option>)}
        </select></label>
        <span>{tables.length}개 테이블{data ? ` · ${query ? '검색 결과 ' : ''}${data.total.toLocaleString()}행 · ${data.columns.length}열` : ''}</span>
      </div>
      <form className="database-search" role="search" aria-label="선택한 테이블 검색" onSubmit={(event) => {
        event.preventDefault()
        setLoading(true); setError(''); setData(null); setPage(1); setQuery(searchInput.trim()); setRevision((value) => value + 1)
      }}>
        <label htmlFor="database-search">테이블 내 검색</label>
        <div>
          <input id="database-search" type="search" maxLength={200} placeholder="검색할 텍스트를 입력하세요" value={searchInput} onChange={(event) => setSearchInput(event.target.value)} disabled={!selected} />
          <Button className="explorer-button filled" type="submit" disabled={!selected || loading}>검색</Button>
          <Button className="explorer-button" disabled={loading || (!query && !searchInput)} onClick={() => {
            setSearchInput('')
            if (query) { setLoading(true); setError(''); setData(null); setPage(1); setQuery('') }
          }}>초기화</Button>
        </div>
        <p>선택한 테이블의 전체 행과 모든 공개 열에서 대소문자 구분 없이 검색합니다.</p>
      </form>
      <p>조회 전용입니다. 인증 정보는 숨기며, 긴 내용은 셀마다 최대 1,000자까지 표시합니다.</p>
      <p>↕ 표시가 있는 컬럼 제목을 누르면 오름차순·내림차순으로 정렬합니다. 빈 값(NULL)은 마지막에 표시합니다.</p>
      {error && <p className="admin-error" role="alert">{error}</p>}
      {loading && <p role="status">테이블을 불러오는 중…</p>}
      {data && <>
        <div className="admin-table-scroll database-scroll" tabIndex={0} role="region" aria-label={`${data.name} 데이터 표`} aria-busy={loading}>
          <table><caption className="sr-only">{data.name} · 전체 {data.total}행</caption>
            <thead><tr>{data.columns.map((column) => <th key={column.name} scope="col" aria-sort={sortBy === column.name ? (sortDir === 'asc' ? 'ascending' : 'descending') : undefined}>
              {column.sortable ? <Button className="database-sort" disabled={loading} aria-label={`${column.name} ${sortBy === column.name && sortDir === 'asc' ? '내림차순' : '오름차순'} 정렬`} onClick={() => {
                setLoading(true); setError(''); setPage(1)
                setSortDir(sortBy === column.name && sortDir === 'asc' ? 'desc' : 'asc'); setSortBy(column.name)
              }}>{column.name} <span aria-hidden="true">{sortBy === column.name ? (sortDir === 'asc' ? '↑' : '↓') : '↕'}</span></Button> : column.name}
              <small>{column.data_type}{column.hidden ? ' · 숨김' : ''}</small>
            </th>)}</tr></thead>
            <tbody>{data.items.map((row, index) => <tr key={index}>{data.columns.map((column) => <td key={column.name}><div className="database-cell">{row[column.name] === null ? <span className="database-null">NULL</span> : row[column.name] === '' ? <span className="database-null">(빈 값)</span> : row[column.name]}{!column.hidden && (row[column.name]?.length ?? 0) >= data.cell_limit && <span className="database-null"> …</span>}</div></td>)}</tr>)}</tbody>
          </table>
        </div>
        {data.total === 0 && <p className="admin-empty">{query ? '검색어와 일치하는 데이터가 없습니다.' : '이 테이블에 데이터가 없습니다.'}</p>}
      </>}
      <nav className="pagination" aria-label="DB 테이블 페이지">
        <Button className="page-button" disabled={loading || page <= 1} onClick={() => navigate(page - 1)}>이전</Button>
        <span>{page} / {Math.max(1, Math.ceil((data?.total ?? 0) / pageSize))}</span>
        <Button className="page-button" disabled={loading || !data || page * pageSize >= data.total} onClick={() => navigate(page + 1)}>다음</Button>
      </nav>
    </section>
  )
}
