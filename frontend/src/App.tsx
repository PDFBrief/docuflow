import { useState } from 'react'
import { AppLayout } from './components/layout/AppLayout'
import { Toast } from './components/common/Toast'
import { NoticeListPage } from './features/notices/NoticeListPage'
import { PreparationPage } from './features/preparation/PreparationPage'
import { LoginDialog } from './features/auth/LoginDialog'
import { AdminPage } from './features/admin/AdminPage'
import { filterSaved } from './features/notices/noticeQuery'
import { useWorkspace } from './hooks/useWorkspace'
import { useNoticeExplorer } from './hooks/useNoticeExplorer'
import { useAuth } from './hooks/useAuth'
import type { AuthState } from './types/auth'
import type { Notice } from './types/workspace'

function WorkspaceApp({ auth, initialNotice, onNoticeChange }: {
  auth: AuthState
  initialNotice: Notice | null
  onNoticeChange: (notice: Notice | null) => void
}) {
  const workspace = useWorkspace(auth.user?.id || null, initialNotice)
  const explorer = useNoticeExplorer()
  const [treeSearch, setTreeSearch] = useState('')
  const [loginOpen, setLoginOpen] = useState(false)
  const [selectedFileId, setSelectedFileId] = useState<string | null>(null)
  const savedResults = filterSaved(workspace.savedNotices, explorer.filters)
  const savedPage = Math.min(
    explorer.filters.page,
    Math.max(1, Math.ceil(savedResults.length / 20)),
  )
  const notices =
    workspace.tab === 'browse'
      ? explorer.data?.items || []
      : savedResults.slice((savedPage - 1) * 20, savedPage * 20)
  const loading = workspace.tab === 'browse' && explorer.loading
  const error = workspace.tab === 'browse' ? explorer.error : ''
  const withLogin = (action: () => void) => {
    if (auth.user) action()
    else setLoginOpen(true)
  }
  const openNotice = (notice: Notice) => {
    setSelectedFileId(null)
    workspace.openNotice(notice)
    onNoticeChange(notice)
  }
  const activeSaved = Boolean(auth.user && workspace.savedNotices.some((notice) => notice.id === workspace.activeNotice?.id))
  return (
    <>
      <AppLayout
        workspaceLoading={workspace.loading}
        workspaceError={workspace.error}
        onWorkspaceRetry={workspace.reload}
        removingNoticeIds={workspace.removingNoticeIds}
        onRemoveNotice={workspace.removeNotice}
        uploadingNoticeIds={workspace.uploadingNoticeIds}
        user={auth.user}
        checkingAuth={auth.checking}
        title={
          workspace.activeNotice
            ? '신청 준비'
            : workspace.tab === 'browse'
              ? '지원사업'
              : '내 준비 목록'
        }
        notices={auth.user ? workspace.savedNotices : []}
        documents={auth.user ? workspace.documents : {}}
        selectedNoticeId={workspace.activeNotice?.id || null}
        selectedFileId={selectedFileId}
        search={treeSearch}
        onSearch={setTreeSearch}
        onNavigate={(tab) => {
          workspace.navigate(tab)
          onNoticeChange(null)
          setSelectedFileId(null)
          explorer.updateFilters({ page: 1 })
        }}
        onNoticeSelect={openNotice}
        onFileSelect={(notice, doc) =>
          withLogin(() => {
            openNotice(notice)
            setSelectedFileId(doc.id)
          })
        }
        onUploadFiles={(notice, files) =>
          withLogin(() => workspace.receiveFiles(files, notice))
        }
        onLogin={() => setLoginOpen(true)}
        onLogout={() => {
          auth
            .logout()
            .catch((reason) =>
              workspace.notify(
                reason instanceof Error
                  ? reason.message
                  : '로그아웃하지 못했습니다.',
              ),
            )
        }}
      >
        {workspace.activeNotice ? (
          <PreparationPage
            isSaved={activeSaved}
            membershipLoading={Boolean(auth.user && workspace.loading)}
            saving={workspace.savingNoticeIds.includes(workspace.activeNotice.id)}
            removing={workspace.removingNoticeIds.includes(workspace.activeNotice.id)}
            onSave={() => withLogin(() => workspace.saveNotice(workspace.activeNotice!))}
            onRemoveNotice={() => workspace.removeNotice(workspace.activeNotice!)}
            uploading={workspace.uploadingNoticeIds.includes(workspace.activeNotice.id)}
            notice={workspace.activeNotice}
            documents={workspace.activeDocuments}
            selectedFileId={selectedFileId}
            onBack={() => { workspace.closeNotice(); onNoticeChange(null) }}
            onFilesSelected={(files) =>
              withLogin(() => workspace.receiveFiles(files))
            }
            onRemoveDocument={workspace.removeDocument}
            onDocumentsChanged={workspace.refreshDocuments}
          />
        ) : (
          <NoticeListPage
            tab={workspace.tab}
            notices={notices}
            total={
              workspace.tab === 'browse'
                ? explorer.data?.total || 0
                : savedResults.length
            }
            page={
              workspace.tab === 'browse' ? explorer.filters.page : savedPage
            }
            savedIds={workspace.savedNotices.map((notice) => notice.id)}
            data={explorer.data}
            refreshing={workspace.tab === 'browse' && explorer.refreshing}
            loading={loading}
            error={error}
            highlighted={null}
            filters={explorer.filters}
            onChange={explorer.updateFilters}
            onToggle={explorer.toggle}
            onReset={explorer.resetFilters}
            onRetry={explorer.retry}
            onOpen={openNotice}
            onSave={(notice) => withLogin(() => workspace.saveNotice(notice))}
          />
        )}
      </AppLayout>
      <Toast message={workspace.toast} />
      {loginOpen && (
        <LoginDialog onClose={() => setLoginOpen(false)} onLogin={auth.login} />
      )}
    </>
  )
}
function App() {
  const auth = useAuth()
  const [openedNotice, setOpenedNotice] = useState<Notice | null>(null)
  if (auth.checking) return <div className="explorer-state" role="status">로그인 상태 확인 중…</div>
  if (auth.user?.is_admin) return <AdminPage auth={auth} />
  // Remount workspace on account changes so another user's personal files cannot remain visible.
  return <WorkspaceApp key={auth.user?.id || 'guest'} auth={auth} initialNotice={openedNotice} onNoticeChange={setOpenedNotice} />
}
export default App
