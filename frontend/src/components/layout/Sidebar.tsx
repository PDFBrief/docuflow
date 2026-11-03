import type { AuthUser } from '../../types/auth'
import type { Doc, Notice, WorkspaceTab } from '../../types/workspace'
import { Button } from '../common/Button'
import { Icon } from '../common/Icon'
import { PersonalFileTree } from '../../features/preparation/PersonalFileTree'

export type SidebarProps = {
  workspaceLoading: boolean
  workspaceError: string
  onWorkspaceRetry: () => void
  uploadingNoticeIds: string[]
  removingNoticeIds: string[]
  onRemoveNotice: (notice: Notice) => void
  user: AuthUser | null
  checkingAuth: boolean
  notices: Notice[]
  documents: Record<string, Doc[]>
  selectedNoticeId: string | null
  selectedFileId: string | null
  search: string
  onSearch: (value: string) => void
  onNavigate: (tab: WorkspaceTab) => void
  onNoticeSelect: (notice: Notice) => void
  onFileSelect: (notice: Notice, doc: Doc) => void
  onUploadFiles: (notice: Notice, files: FileList | null) => void
  onLogin: () => void
  onLogout: () => void
  onClose: () => void
}
export function Sidebar({
  workspaceLoading,
  workspaceError,
  onWorkspaceRetry,
  user,
  checkingAuth,
  onNavigate,
  onClose,
  onLogin,
  onLogout,
  ...tree
}: SidebarProps) {
  return (
    <aside className="explorer-sidebar" aria-label="개인 파일 탐색기">
      <div className="explorer-brand-row">
        <a
          className="explorer-brand"
          href="/"
          onClick={(event) => {
            event.preventDefault()
            onNavigate('browse')
            onClose()
          }}
        >
          docuflow<span>.</span>
        </a>
        <Button
          className="icon-button drawer-close"
          aria-label="탐색기 닫기"
          onClick={onClose}
        >
          <Icon name="close" />
        </Button>
      </div>
      {checkingAuth ? (
        <div className="sidebar-auth-pending" role="status">
          로그인 상태 확인 중…
        </div>
      ) : user ? (
        <>
          {workspaceError && <div className="workspace-load-error" role="alert">{workspaceError}<Button onClick={onWorkspaceRetry}>다시 불러오기</Button></div>}
          {workspaceLoading && !tree.notices.length ? <div className="sidebar-auth-pending" role="status">준비 목록을 불러오는 중…</div> : <PersonalFileTree {...tree} />}
          <div className="sidebar-account">
            <span className="avatar">{user.username.slice(0, 1)}</span>
            <span title={user.username}>{user.username}</span>
            <Button className="text-button" onClick={onLogout}>
              로그아웃
            </Button>
          </div>
        </>
      ) : (
        <>
          <div className="sidebar-signin">
            <span className="sidebar-signin-icon">
              <Icon name="folder" size={27} />
            </span>
            <h2>내 서류를 한곳에</h2>
            <p>
              로그인하고 지원사업별로
              <br />
              서류를 모아 정리해 보세요.
            </p>
            <Button
              className="explorer-button filled"
              onClick={() => {
                onClose()
                onLogin()
              }}
            >
              로그인
              <Icon name="arrow" size={16} />
            </Button>
          </div>
          <div className="sidebar-guest-note">
            로그인하면 내가 업로드한 파일을
            <br />
            이곳에서 확인할 수 있어요.
          </div>
        </>
      )}
    </aside>
  )
}
