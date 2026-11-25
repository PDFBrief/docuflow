import { useState } from 'react'
import type {
  Notice,
  NoticeFilters as Filters,
  NoticeResponse,
  WorkspaceTab,
} from '../../types/workspace'
import { Button } from '../../components/common/Button'
import { Icon } from '../../components/common/Icon'
import { NoticeCard } from './NoticeCard'
import { NoticeFilters } from './NoticeFilters'
import { noticePageNumbers } from './noticeQuery'

type Props = {
  tab: WorkspaceTab
  notices: Notice[]
  total: number
  page: number
  savedIds: string[]
  data: NoticeResponse | null
  refreshing?: boolean
  loading: boolean
  error: string
  highlighted: string | null
  filters: Filters
  onChange: (patch: Partial<Filters>) => void
  onToggle: (
    key: 'category' | 'status' | 'target',
    value: string,
  ) => void
  onReset: () => void
  onRetry: () => void
  onOpen: (notice: Notice) => void
  onSave: (notice: Notice) => void
}
export function NoticeListPage({
  tab,
  notices,
  total,
  page,
  savedIds,
  data,
  loading,
  refreshing = false,
  error,
  highlighted,
  filters,
  onChange,
  onToggle,
  onReset,
  onRetry,
  onOpen,
  onSave,
}: Props) {
  const pages = Math.max(1, Math.ceil(total / 20))
  const shownPages = noticePageNumbers(page, pages)
  const [jumpGap, setJumpGap] = useState<number | null>(null)
  const [jumpPage, setJumpPage] = useState('')
  const [date] = useState(() =>
    new Intl.DateTimeFormat('sv-SE', { timeZone: 'Asia/Seoul' })
      .format(new Date())
      .replaceAll('-', '.'),
  )
  return (
    <>
      <div className="explorer-heading">
        <div>
          <div className="explorer-breadcrumb">
            워크스페이스 / {tab === 'browse' ? '공고 탐색' : '내 준비 목록'}
          </div>
          <h1>
            {tab === 'browse'
              ? '우리 기업의 다음 기회를 찾아보세요'
              : '신청 준비, 한곳에서 차근차근'}
          </h1>
        </div>
        <span>
          {date} 기준
        </span>
      </div>
      <NoticeFilters
        filters={filters}
        onChange={onChange}
        onToggle={onToggle}
        onReset={onReset}
      />
      <div className="explorer-results-heading">
        <div className="notice-results-title">
          <h2>
            {tab === 'browse' ? '지원사업 공고' : '내 준비 목록'}{' '}
            <span>{loading ? '…' : total.toLocaleString() + '건'}</span>
          </h2>
          {tab === 'browse' && (
            <Button
              className="explorer-button notice-refresh-button"
              aria-label="공고 목록 새로고침"
              aria-busy={loading || refreshing}
              disabled={loading || refreshing}
              onClick={onRetry}
              title="기업마당에서 최신 공고를 가져옵니다"
            >
              <Icon name="refresh" size={14} />
              {refreshing ? '서버에서 수집 중' : loading ? '불러오는 중' : '새로고침'}
            </Button>
          )}
        </div>
      </div>
      <div aria-live="polite" className="sr-only">
        {loading ? '공고를 불러오는 중' : error || '검색 결과 ' + total + '건'}
      </div>
      {tab === 'browse' && !loading && data?.searchMode === 'text_only' && (
        <p role="status">의미 검색을 준비 중이거나 잠시 사용할 수 없어 텍스트 검색 결과를 표시합니다.</p>
      )}
      {error && data && <p role="alert">{error}</p>}
      {error && !data ? (
        <div className="explorer-state" role="alert">
          <Icon name="file" size={30} />
          <h3>공고를 불러오지 못했어요</h3>
          <p>{error}</p>
          <Button className="explorer-button filled" onClick={onRetry}>
            다시 시도
          </Button>
        </div>
      ) : loading && !data ? (
        <div className="explorer-card-grid" aria-label="공고 로딩 중">
          {Array.from({ length: 6 }, (_, i) => (
            <div className="card-skeleton" key={i}>
              <i />
              <i />
              <i />
              <i />
            </div>
          ))}
        </div>
      ) : notices.length === 0 ? (
        <div className="explorer-state">
          <Icon name="search" size={32} />
          <h3>조건에 맞는 공고가 없어요</h3>
          <p>
            {tab === 'saved' ? '공고 탐색에서 관심 공고를 담거나 필터를 변경해 보세요.' : '검색어나 필터를 변경해 보세요.'}
          </p>
          <Button className="explorer-button" onClick={onReset}>
            필터 초기화
          </Button>
        </div>
      ) : (
        <>
          <div className="explorer-card-grid">
            {notices.map((n) => (
              <NoticeCard
                key={n.id}
                notice={n}
                isSaved={savedIds.includes(n.id)}
                selected={highlighted === n.id}
                onOpen={onOpen}
                onSave={onSave}
              />
            ))}
          </div>
          {pages > 1 && (
            <nav className="pagination" aria-label="공고 페이지">
              <Button
                className="page-button"
                disabled={page <= 1}
                onClick={() => onChange({ page: page - 1 })}
              >
                이전
              </Button>
              {shownPages.map((n, i) => (
                <span key={n}>
                  {i > 0 && n - shownPages[i - 1] > 1 && (
                    <span className="page-gap-container">
                      <Button
                        className="page-button page-gap"
                        aria-label="페이지 번호 입력"
                        aria-expanded={jumpGap === n}
                        onClick={() => {
                          setJumpGap(jumpGap === n ? null : n)
                          setJumpPage('')
                        }}
                      >
                        …
                      </Button>
                      {jumpGap === n && (
                        <form
                          className="page-jump"
                          onKeyDown={(event) => {
                            if (event.key === 'Escape') setJumpGap(null)
                          }}
                          onSubmit={(event) => {
                            event.preventDefault()
                            const target = Number(jumpPage)
                            if (!Number.isInteger(target) || target < 1 || target > pages) return
                            setJumpGap(null)
                            onChange({ page: target })
                          }}
                        >
                          <label>
                            이동할 페이지 (1–{pages})
                            <input
                              autoFocus
                              type="number"
                              min={1}
                              max={pages}
                              step={1}
                              required
                              value={jumpPage}
                              onChange={(event) => setJumpPage(event.target.value)}
                            />
                          </label>
                          <Button className="page-button" type="submit">이동</Button>
                          <Button className="page-button" type="button" onClick={() => setJumpGap(null)}>닫기</Button>
                        </form>
                      )}
                    </span>
                  )}
                  <Button
                    className={'page-button' + (n === page ? ' current' : '')}
                    aria-current={n === page ? 'page' : undefined}
                    onClick={() => onChange({ page: n })}
                  >
                    {n}
                  </Button>
                </span>
              ))}
              <Button
                className="page-button"
                disabled={page >= pages}
                onClick={() => onChange({ page: page + 1 })}
              >
                다음
              </Button>
            </nav>
          )}
        </>
      )}

    </>
  )
}
