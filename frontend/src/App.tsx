import { useRef, useState } from 'react'

type Notice = { id: number; title: string; agency: string; area: string; field: string; period: string; days: string; description: string }
type Doc = { id: number; name: string; size: string; category: string }
const notices: Notice[] = [
  { id: 1, title: '2026년 해외지사화 지원사업 참여기업 모집', agency: '대구광역시 · 대구테크노파크', area: '대구', field: '수출', period: '2026.10.20 — 2026.11.20', days: 'D-25', description: '해외시장 진출을 준비하는 지역 기업의 현지 마케팅과 판로 개척을 지원합니다.' },
  { id: 2, title: '2026년 대만 헬스케어 엑스포 공동관 참가기업 모집', agency: '대구광역시 · 대구테크노파크', area: '대구', field: '판로', period: '2026.10.20 — 2026.10.30', days: 'D-4', description: '헬스케어 분야 기업의 해외 전시회 참가와 글로벌 비즈니스 기회 확대를 지원합니다.' },
  { id: 3, title: '중소기업 디지털 전환 컨설팅 지원사업', agency: '중소벤처기업부 · 중소벤처기업진흥공단', area: '전국', field: '경영', period: '2026.10.15 — 2026.11.13', days: 'D-18', description: '기업의 디지털 역량을 진단하고 업무 환경에 맞는 전환 전략 수립을 돕습니다.' },
  { id: 4, title: '2026년 우수 스포츠용품 선정 참여기업 모집', agency: '문화체육관광부 · 국민체육진흥공단', area: '전국', field: '인증', period: '2026.10.01 — 2026.10.30', days: 'D-4', description: '국내 스포츠용품의 품질 경쟁력을 높이고 우수 제품의 시장 진출을 지원합니다.' },
  { id: 5, title: '지역 제조기업 기술사업화 지원사업', agency: '경기도 · 경기테크노파크', area: '경기', field: '기술', period: '2026.10.19 — 2026.11.27', days: 'D-32', description: '보유 기술의 시제품 제작과 제품 고도화를 통해 사업화를 지원합니다.' },
  { id: 6, title: '중소기업 온라인 판로 확대 지원사업', agency: '중소벤처기업부 · 한국중소벤처기업유통원', area: '전국', field: '판로', period: '2026.10.12 — 2026.11.06', days: 'D-11', description: '온라인 판매를 시작하는 기업의 콘텐츠 제작과 유통채널 입점을 지원합니다.' },
]
const initialCategories = ['신청서', '사업계획서', '기업증빙', '재무자료', '동의서', '기타']
function Icon({ name, size = 20 }: { name: string; size?: number }) {
  const paths: Record<string, string> = { grid: 'M3 3h7v7H3z M14 3h7v7h-7z M3 14h7v7H3z M14 14h7v7h-7z', folder: 'M3 7V5h6l2 2h10v13H3z', search: 'M21 21l-5-5 M18 10a8 8 0 1 1-16 0 8 8 0 0 1 16 0', arrow: 'M5 12h14 M13 6l6 6-6 6', upload: 'M12 16V3 M7 8l5-5 5 5 M3 16v5h18v-5', file: 'M5 3h9l5 5v13H5z M14 3v6h5 M8 13h8 M8 17h5', check: 'M5 12l4 4L19 6', plus: 'M12 5v14 M5 12h14', clock: 'M12 7v5l3 2 M22 12a10 10 0 1 1-20 0 10 10 0 0 1 20 0', chevron: 'M9 5l7 7-7 7', back: 'M19 12H5 M11 6l-6 6 6 6', settings: 'M4 7h16 M4 17h16 M8 4v6 M16 14v6', close: 'M6 6l12 12 M18 6 6 18' }
  return <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d={paths[name] || paths.file} /></svg>
}
function App() {
  const [tab, setTab] = useState<'browse' | 'saved'>('browse')
  const [saved, setSaved] = useState<number[]>([1, 2])
  const [selected, setSelected] = useState<number | null>(null)
  const [query, setQuery] = useState('')
  const [field, setField] = useState('전체')
  const [area, setArea] = useState('전체 지역')
  const [documents, setDocuments] = useState<Record<number, Doc[]>>({})
  const [categories, setCategories] = useState(initialCategories)
  const [editing, setEditing] = useState(false)
  const [newCategory, setNewCategory] = useState('')
  const [toast, setToast] = useState('')
  const [dragging, setDragging] = useState(false)
  const input = useRef<HTMLInputElement>(null)
  const active = notices.find(n => n.id === selected)
  const docs = selected ? documents[selected] || [] : []
  const notify = (message: string) => { setToast(message); window.setTimeout(() => setToast(''), 3500) }
  const add = (id: number) => { setSaved(s => [...s, id]); notify('내 준비 목록에 추가했어요.') }
  const receiveFiles = (files: FileList | null) => {
    if (!files || selected === null) return
    const supported = /\.(zip|pdf|png|jpg|jpeg|hwp|hwpx|docx|xlsx|pptx)$/i
    const accepted = Array.from(files).filter(f => supported.test(f.name))
    setDocuments(prev => ({ ...prev, [selected]: [...(prev[selected] || []), ...accepted.map((f, i) => ({ id: Date.now() + i, name: f.name, size: f.size < 1048576 ? (f.size / 1024).toFixed(1) + ' KB' : (f.size / 1048576).toFixed(1) + ' MB', category: '미분류' }))] }))
    notify(accepted.length === files.length ? '파일을 목록에 추가했어요. 이 화면에서는 서버에 전송되지 않아요.' : '지원하지 않는 형식은 제외했어요.')
  }
  const filtered = notices.filter(n => (tab !== 'saved' || saved.includes(n.id)) && (field === '전체' || n.field === field) && (area === '전체 지역' || n.area === area) && (n.title + n.agency).includes(query))
  return <div className="app-shell">
    <aside className="sidebar">
      <a className="brand" href="#" onClick={e => { e.preventDefault(); setSelected(null); setTab('browse') }}><span className="brand-icon"><Icon name="file" size={23} /></span>docu<span className="brand-light">flow</span><span className="brand-dot">.</span></a>
      <div className="workspace-label">WORKSPACE</div>
      <nav aria-label="메인 메뉴">
        <button className={tab === 'browse' ? 'nav-item active' : 'nav-item'} onClick={() => { setTab('browse'); setSelected(null) }}><Icon name="grid" />공고 탐색</button>
        <button className={tab === 'saved' ? 'nav-item active' : 'nav-item'} onClick={() => { setTab('saved'); setSelected(null) }}><Icon name="folder" />내 준비 목록<span className="nav-count">{saved.length}</span></button>
      </nav>
      <div className="side-help"><span className="help-spark">✧</span><strong>서류 준비를 더 가볍게</strong><p>공고별로 자료를 모으고<br />필요한 서류를 정리하세요.</p><span className="help-pill">나만의 신청 준비 공간</span></div>
      <div className="profile"><span className="avatar">나</span><div><strong>내 워크스페이스</strong><small>개인 작업 공간</small></div><span className="profile-dot" /></div>
    </aside>
    <div className="main-shell">
      <header className="topbar"><div>워크스페이스 <span>/</span> <strong>{active ? '신청 준비' : tab === 'browse' ? '공고 탐색' : '내 준비 목록'}</strong></div><span className="demo-badge"><span />화면 미리보기 · 예시 데이터</span></header>
      <main>
        {active ? <>
          <button className="back-button" onClick={() => setSelected(null)}><Icon name="back" size={16} />내 준비 목록으로</button>
          <div className="detail-heading"><div><div className="tags"><span className="tag teal">{active.field}</span><span className="tag">{active.area}</span><span className="deadline">{active.days}</span></div><h1>{active.title}</h1><p>{active.agency} <span className="dot-separator">·</span> {active.period}</p></div><span className="status-badge">서류 준비 중</span></div>
          <div className="steps"><span className="done"><b>1</b>공고 선택<Icon name="check" size={15} /></span><i /><span className="current"><b>2</b>서류 업로드</span><i /><span><b>3</b>분류 확인</span><i /><span><b>4</b>결과 다운로드</span></div>
          <div className="detail-grid"><div>
            <section className="panel"><div className="panel-title"><h2>관련 서류 업로드</h2><span>공고별로 안전하게 정리</span></div><p className="section-description">이 공고에 사용할 신청서와 증빙자료를 한곳에 모아보세요.</p>
              <div className={'dropzone' + (dragging ? ' dragging' : '')} onDragOver={e => { e.preventDefault(); setDragging(true) }} onDragLeave={() => setDragging(false)} onDrop={e => { e.preventDefault(); setDragging(false); receiveFiles(e.dataTransfer.files) }}>
                <span className="upload-symbol"><Icon name="upload" size={27} /></span><h3>파일을 여기에 끌어다 놓으세요</h3><p>ZIP으로 한 번에, 또는 파일을 개별로 추가할 수 있어요.</p><button className="primary" onClick={() => input.current?.click()}><Icon name="plus" size={17} />파일 선택</button><small>ZIP, PDF, 이미지, HWP·HWPX, Word, Excel, PowerPoint</small>
                <input ref={input} type="file" multiple accept=".zip,.pdf,.png,.jpg,.jpeg,.hwp,.hwpx,.docx,.xlsx,.pptx" hidden onChange={e => { receiveFiles(e.target.files); e.target.value = '' }} />
              </div>
              <div className="files-header"><h3>업로드 파일 <span>{docs.length}</span></h3><span>현재 화면에서만 보관됩니다</span></div>
              {docs.length === 0 ? <div className="empty-files"><Icon name="file" size={27} /><p>아직 추가한 파일이 없어요.</p><small>위에서 파일을 추가하면 여기에 표시됩니다.</small></div> : <div className="file-list">{docs.map(doc => <div className="file-row" key={doc.id}><span className="file-symbol"><Icon name="file" /></span><div className="file-name"><strong>{doc.name}</strong><small>{doc.size}</small></div><select aria-label={doc.name + ' 분류'} value={doc.category} onChange={e => setDocuments(prev => ({ ...prev, [active.id]: docs.map(d => d.id === doc.id ? { ...d, category: e.target.value } : d) }))}><option>미분류</option>{categories.map(c => <option key={c}>{c}</option>)}</select><button className="icon-button" aria-label={doc.name + ' 삭제'} onClick={() => setDocuments(prev => ({ ...prev, [active.id]: docs.filter(d => d.id !== doc.id) }))}><Icon name="close" size={16} /></button></div>)}</div>}
              <div className="panel-footer"><span>자동분류 기능은 연결 준비 중이에요.</span><button className="primary" disabled>AI 분류 시작<Icon name="arrow" size={17} /></button></div>
            </section>
          </div><div className="right-column"><section className="panel category-panel"><div className="panel-title"><h2>분류 카테고리</h2><button className="text-button" onClick={() => setEditing(!editing)}><Icon name="settings" size={16} />{editing ? '완료' : '설정'}</button></div><p className="section-description">이 기준으로 서류를 나눠 정리해요.<br />위에서부터 우선순위를 적용합니다.</p><div className="category-list">{categories.map((c, i) => <div key={c}><span className="category-number">{String(i + 1).padStart(2, '0')}</span><Icon name="folder" size={17} /><strong>{c}</strong>{editing ? <button className="icon-button" aria-label={c + ' 카테고리 삭제'} onClick={() => setCategories(categories.filter(v => v !== c))}><Icon name="close" size={14} /></button> : <span className="category-count">{docs.filter(d => d.category === c).length}</span>}</div>)}</div>{editing && <form className="category-form" onSubmit={e => { e.preventDefault(); const value = newCategory.trim(); if (value && value !== '미분류' && !categories.includes(value)) { setCategories([...categories, value]); setNewCategory('') } }}><input aria-label="새 카테고리" placeholder="새 카테고리 이름" value={newCategory} onChange={e => setNewCategory(e.target.value)} /><button className="icon-button" aria-label="카테고리 추가"><Icon name="plus" size={18} /></button></form>}</section><section className="tip-card"><span>✧</span><h3>정리는 간단하게, 확인은 꼼꼼하게</h3><p>AI가 문서 내용을 읽고 분류하면, 결과를 확인한 뒤 폴더별 ZIP으로 내려받을 수 있어요.</p><small>현재는 파일 추가와 수동 분류를 체험할 수 있는 화면입니다.</small></section></div></div>
        </> : <>
          <div className="page-heading"><div><div className="eyebrow">YOUR NEXT OPPORTUNITY</div><h1>{tab === 'browse' ? '우리 기업의 다음 기회를 찾아보세요' : '신청 준비, 한곳에서 차근차근'}</h1><p>{tab === 'browse' ? '관심 있는 지원사업을 담고, 필요한 서류를 한곳에서 준비하세요.' : '담아둔 공고를 열어 관련 자료를 업로드하고 정리하세요.'}</p></div><span className="heading-mark"><Icon name="folder" size={42} /></span></div>
          <div className="summary-grid"><div className="summary-card"><span className="stat-icon teal-bg"><Icon name="grid" size={22} /></span><div><p>둘러볼 지원사업</p><strong>{notices.length}<small>건</small></strong></div><span className="stat-note">예시 공고</span></div><div className="summary-card"><span className="stat-icon blue-bg"><Icon name="folder" size={22} /></span><div><p>내 준비 목록</p><strong>{saved.length}<small>건</small></strong></div><button className="text-button" onClick={() => { setTab('saved'); setField('전체'); setArea('전체 지역'); setQuery('') }}>목록 보기<Icon name="arrow" size={15} /></button></div><div className="summary-card"><span className="stat-icon orange-bg"><Icon name="file" size={22} /></span><div><p>모아둔 서류</p><strong>{Object.values(documents).reduce((s, d) => s + d.length, 0)}<small>개</small></strong></div><span className="stat-note">차근차근 준비해요</span></div></div>
          <section className="listing"><div className="listing-heading"><h2>{tab === 'browse' ? '지원사업 공고' : '내가 담은 공고'} <span>{filtered.length}</span></h2><span className="list-caption">2026.10.26 기준 · 화면 구성용 예시</span></div><div className="filters"><label className="search-box"><Icon name="search" size={19} /><input placeholder="공고명이나 기관명을 검색해 보세요" aria-label="공고 검색" value={query} onChange={e => setQuery(e.target.value)} /></label><select aria-label="지역 필터" value={area} onChange={e => setArea(e.target.value)}>{['전체 지역', '전국', '대구', '경기'].map(v => <option key={v}>{v}</option>)}</select></div><div className="field-tabs">{['전체', '수출', '판로', '경영', '인증', '기술'].map(v => <button className={field === v ? 'selected' : ''} key={v} onClick={() => setField(v)}>{v}</button>)}</div>
          <div className="notice-grid">{filtered.map(n => <article className="notice-card" key={n.id}><div className="card-top"><div className="tags"><span className="tag teal">{n.field}</span><span className="tag">{n.area}</span></div><span className={'deadline' + (n.days === 'D-4' ? ' urgent' : '')}>{n.days}</span></div><p className="agency">{n.agency}</p><h3>{n.title}</h3><p className="notice-description">{n.description}</p><div className="notice-period"><Icon name="clock" size={15} />{n.period}</div><div className="card-bottom"><span className="recruiting"><i />모집 중 · 예시</span>{saved.includes(n.id) ? <button className="open-button" onClick={() => { setSelected(n.id); setTab('saved') }}>준비 공간 열기<Icon name="arrow" size={16} /></button> : <button className="save-button" onClick={() => add(n.id)}><Icon name="plus" size={16} />준비 목록에 추가</button>}</div></article>)}</div>
          {filtered.length === 0 && <div className="empty-state"><Icon name="search" size={32} /><h3>{tab === 'saved' && saved.length === 0 ? '준비할 공고를 담아보세요' : '조건에 맞는 공고가 없어요'}</h3><p>검색어나 필터를 바꿔 다시 찾아보세요.</p><button className="text-button" onClick={() => { setQuery(''); setField('전체'); setArea('전체 지역') }}>필터 초기화</button></div>}</section>
          <div className="bottom-guide"><span className="guide-number">01</span><span>관심 공고 담기</span><Icon name="chevron" size={14} /><span className="guide-number">02</span><span>관련 서류 업로드</span><Icon name="chevron" size={14} /><span className="guide-number">03</span><span>분류하고 정리하기</span><span className="guide-caption">신청 준비의 흐름을 한눈에</span></div>
        </>}
        <footer>docuflow <span>서류 정리부터 시작하는, 더 편한 신청 준비</span></footer>
      </main>
    </div>
    {toast && <div className="toast" role="status"><Icon name="check" size={18} />{toast}</div>}
  </div>
}
export default App
