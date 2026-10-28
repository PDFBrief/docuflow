import type { Notice } from '../../types/workspace'
import { Icon } from '../../components/common/Icon'
import { FileBadge } from '../../components/common/FileBadge'

function dateLabel(value: string) {
  const match = value?.match(/^(\d{4})[-./]?(\d{2})[-./]?(\d{2})/)
  return match ? match.slice(1).join('.') : ''
}
export function NoticeDetails({ notice }: { notice: Notice }) {
  const rows = [
    ['소관부처·지자체', notice.agency],
    ['사업수행기관', notice.executingAgency],
    ['지원대상', notice.target],
    ['신청기간', notice.applicationPeriod],
    ['사업개요', notice.overview || notice.description],
    ['사업신청 방법', notice.applicationMethod],
    ['문의처', notice.contact],
  ]
  const created = dateLabel(notice.createdAt)
  const updated = dateLabel(notice.updatedAt)
  return (
    <section className="notice-detail-panel" aria-labelledby="notice-detail-title">
      <header className="notice-detail-header">
        <div>
          <h2 id="notice-detail-title">공고 상세</h2>
          {created && <p>등록일 {created}{updated && updated !== created ? ' · 수정일 ' + updated : ''}</p>}
        </div>
        {notice.url && <a className="explorer-button notice-source-link" href={notice.url} target="_blank" rel="noopener noreferrer">
          원문 보기<Icon name="arrow" size={13} />
        </a>}
      </header>
      <dl className="notice-detail-rows">
        {rows.map(([label, value]) => <div className="notice-detail-row" key={label}>
          <dt>{label}</dt>
          <dd className={!value ? 'notice-detail-missing' : undefined}>{value || '제공된 정보가 없습니다.'}
            {label === '사업신청 방법' && notice.applicationUrl && <a className="notice-application-link" href={notice.applicationUrl} target="_blank" rel="noopener noreferrer">신청 페이지 열기<Icon name="arrow" size={13} /></a>}
          </dd>
        </div>)}
        <div className="notice-detail-row">
          <dt>첨부파일</dt>
          <dd>
            {notice.files.length ? <div className="notice-detail-attachments">
              <p>기관에서 제공하는 공고문·신청 양식</p>
              {notice.files.map((file, index) => file.downloadUrl ?
                <a className="notice-detail-file" key={file.name + index} href={file.downloadUrl} target="_blank" rel="noopener noreferrer">
                  <FileBadge ext={file.ext} /><span>{file.name}</span><Icon name="download" size={15} />
                </a> : <div className="notice-detail-file unavailable" key={file.name + index}>
                  <FileBadge ext={file.ext} /><span>{file.name}</span>
                </div>)}
            </div> : <span className="notice-detail-missing">등록된 첨부파일이 없습니다.</span>}
          </dd>
        </div>
      </dl>
    </section>
  )
}
