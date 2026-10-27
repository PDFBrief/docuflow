import type { Notice } from '../../types/workspace'
import { Button } from '../../components/common/Button'
import { Icon } from '../../components/common/Icon'
import { FileBadge } from '../../components/common/FileBadge'
import { deadlineLabel, periodLabel } from './noticeQuery'

type Props = {
  notice: Notice
  isSaved: boolean
  selected: boolean
  onOpen: (notice: Notice) => void
  onSave: (notice: Notice) => void
}
export function NoticeCard({
  notice: n,
  isSaved,
  selected,
  onOpen,
  onSave,
}: Props) {
  return (
    <article
      id={'notice-' + n.id}
      className={'explorer-card' + (selected ? ' selected' : '')}
      aria-label={n.title}
    >
      <div className="explorer-card-tags">
        <span className="notice-tag">{n.category}</span>
        <span
          className={'day-badge' + (n.status === 'closing' ? ' closing' : '')}
        >
          {deadlineLabel(n)}
        </span>
        {selected && <span className="selected-label">탐색기에서 선택됨</span>}
      </div>
      <h3>
        {n.url ? (
          <a href={n.url} target="_blank" rel="noreferrer">
            {n.title}
            <Icon name="arrow" size={15} />
          </a>
        ) : (
          n.title
        )}
      </h3>
      <div className="explorer-meta">
        <span>{n.agency || '기관 미정'}</span>
        <span title={n.regions.join(' · ')}>
          {n.regions.length > 2
            ? n.regions[0] + ' 외 ' + (n.regions.length - 1) + '개 지역'
            : n.regions.join(' · ')}
        </span>
        <span>{periodLabel(n)}</span>
      </div>
      {n.files.length > 0 && (
        <div className="notice-files">
          {n.files.map((file, i) =>
            file.downloadUrl ? (
              <a
                className="notice-file-chip"
                href={file.downloadUrl}
                key={file.name + i}
                target="_blank"
                rel="noreferrer"
                title={file.name + ' · 원본 열기'}
              >
                <FileBadge ext={file.ext} />
                <span>{file.name}</span>
              </a>
            ) : (
              <span
                className="notice-file-chip"
                key={file.name + i}
                title={file.name}
              >
                <FileBadge ext={file.ext} />
                <span>{file.name}</span>
              </span>
            ),
          )}
        </div>
      )}
      <div className="explorer-card-actions">
        {/* TODO: Connect draft agent once the workflow is implemented. */}
        <Button
          className="explorer-button filled"
          disabled
          title="초안 작성 에이전트 연결 예정"
        >
          초안 작성
        </Button>
        <Button
          className={'explorer-button' + (isSaved ? ' saved' : '')}
          disabled={isSaved}
          onClick={() => onSave(n)}
        >
          {isSaved ? (
            <>
              <Icon name="check" size={14} />
              담김
            </>
          ) : (
            '준비 목록에 담기'
          )}
        </Button>
        {isSaved && (
          <Button className="prepare-link" onClick={() => onOpen(n)}>
            준비 공간
            <Icon name="arrow" size={14} />
          </Button>
        )}
      </div>
    </article>
  )
}
