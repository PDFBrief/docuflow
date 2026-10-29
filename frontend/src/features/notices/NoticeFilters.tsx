import { useState } from 'react'
import type { NoticeFilters as Filters } from '../../types/workspace'
import { Button } from '../../components/common/Button'
import { Icon } from '../../components/common/Icon'
import { CATEGORIES, REGIONS, TARGETS, STATUSES } from './noticeQuery'

type Props = {
  filters: Filters
  onChange: (patch: Partial<Filters>) => void
  onToggle: (
    key: 'category' | 'status' | 'target' | 'fileType',
    value: string,
  ) => void
  onReset: () => void
}
export function NoticeFilters({
  filters: f,
  onChange,
  onToggle,
  onReset,
}: Props) {
  const [search, setSearch] = useState({ applied: f.q, draft: f.q })
  // Keep draft input aligned with URL navigation and applied-filter changes.
  if (search.applied !== f.q) {
    setSearch({ applied: f.q, draft: f.q })
  }
  const reset = () => {
    setSearch({ applied: '', draft: '' })
    onReset()
  }
  const groups = [
    {
      key: 'category',
      label: '분야',
      options: CATEGORIES.map((value) => ({ value, label: value })),
    },
    { key: 'status', label: '접수 상태', options: STATUSES },
    {
      key: 'target',
      label: '지원 대상',
      options: TARGETS.map((value) => ({ value, label: value })),
    },
  ] as const
  const active = [
    ...(f.q ? [{ key: 'q', value: f.q, label: '검색: ' + f.q }] : []),
    ...(f.explorer
      ? [
          {
            key: 'explorer',
            value: f.explorer,
            label: '파일 검색: ' + f.explorer,
          },
        ]
      : []),
    ...(f.region ? [{ key: 'region', value: f.region, label: f.region }] : []),
    ...groups.flatMap((group) =>
      f[group.key].map((value) => ({
        key: group.key,
        value,
        label: group.options.find((o) => o.value === value)?.label || value,
      })),
    ),
    ...f.fileType.map((value) => ({
      key: 'fileType',
      value,
      label: value.toUpperCase(),
    })),
    ...(f.ocrDone
      ? [{ key: 'ocrDone', value: 'true', label: 'OCR 완료만' }]
      : []),
    ...(f.sort !== 'deadline'
      ? [
          {
            key: 'sort',
            value: f.sort,
            label: f.sort === 'latest' ? '최신 등록순' : '조회수순',
          },
        ]
      : []),
  ]
  const remove = (key: string, value: string) => {
    if (
      key === 'category' ||
      key === 'status' ||
      key === 'target' ||
      key === 'fileType'
    )
      onToggle(key, value)
    else if (key === 'ocrDone') onChange({ ocrDone: false })
    else if (key === 'sort') onChange({ sort: 'deadline' })
    else onChange({ [key]: '' })
  }
  return (
    <section className="explorer-filter-panel" aria-label="공고 필터">
      <div className="filter-inputs">
        <form className="notice-search-form" role="search" onSubmit={(event) => {
          event.preventDefault()
          const query = search.draft.trim()
          setSearch({ applied: query, draft: query })
          onChange({ q: query })
        }}>
        <label className="explorer-input">
          <Icon name="search" size={17} />
          <input
            aria-label="공고 검색"
            placeholder="공고명, 기관, 키워드로 검색"
            maxLength={200}
            value={search.draft}
            onChange={(e) => setSearch({ applied: f.q, draft: e.target.value })}
            onKeyDown={(event) => {
              if (event.key === 'Enter' && (event.nativeEvent.isComposing || event.keyCode === 229)) {
                event.preventDefault()
              }
            }}
          />
        </label>
        <Button type="submit" className="explorer-button filled">검색</Button>
        </form>
        <select
          aria-label="지역 필터"
          value={f.region}
          onChange={(e) => onChange({ region: e.target.value })}
        >
          <option value="">전체 지역</option>
          {REGIONS.map((region) => (
            <option key={region}>{region}</option>
          ))}
        </select>
        <select
          aria-label="정렬"
          value={f.sort}
          disabled={Boolean(f.q)}
          onChange={(e) =>
            onChange({ sort: e.target.value as Filters['sort'] })
          }
        >
          {f.q ? <option value={f.sort}>관련도순</option> : <>
          <option value="deadline">마감 임박순</option>
          <option value="latest">최신 등록순</option>
          <option value="views">조회수순</option>
          </>}
        </select>
      </div>
      {groups.map((group) => (
        <div className="filter-group" key={group.key}>
          <span className="filter-label">{group.label}</span>
          <div className="filter-options">
            <Button
              className={'filter-chip' + (!f[group.key].length ? ' on' : '')}
              aria-pressed={!f[group.key].length}
              onClick={() => onChange({ [group.key]: [] })}
            >
              전체
            </Button>
            {group.options.map((option) => (
              <Button
                key={option.value}
                className={
                  'filter-chip' +
                  (f[group.key].includes(option.value) ? ' on' : '')
                }
                aria-pressed={f[group.key].includes(option.value)}
                onClick={() => onToggle(group.key, option.value)}
              >
                {option.label}
              </Button>
            ))}
          </div>
        </div>
      ))}
      <div className="filter-group">
        <span className="filter-label">파일 형식</span>
        <div className="filter-options">
          {['pdf', 'hwp'].map((type) => (
            <Button
              key={type}
              className={
                'filter-chip' + (f.fileType.includes(type) ? ' on' : '')
              }
              aria-pressed={f.fileType.includes(type)}
              onClick={() => onToggle('fileType', type)}
            >
              {type.toUpperCase()}
            </Button>
          ))}
          <Button
            className={'filter-chip' + (f.ocrDone ? ' on' : '')}
            aria-pressed={f.ocrDone}
            onClick={() => onChange({ ocrDone: !f.ocrDone })}
          >
            OCR 완료만
          </Button>
        </div>
      </div>
      {active.length > 0 && (
        <div className="active-filters">
          <span>적용된 필터</span>
          <div className="active-filter-list">
            {active.map((item) => (
              <Button
                key={item.key + item.value}
                className="active-filter"
                aria-label={item.label + ' 필터 해제'}
                onClick={() => remove(item.key, item.value)}
              >
                {item.label}
                <Icon name="close" size={12} />
              </Button>
            ))}
          </div>
          <Button className="filter-reset" onClick={reset}>
            필터 초기화
          </Button>
        </div>
      )}
    </section>
  )
}
