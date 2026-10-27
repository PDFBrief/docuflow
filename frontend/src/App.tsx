import { useState } from 'react'
import { AppLayout } from './components/layout/AppLayout'
import { Toast } from './components/common/Toast'
import { NoticeListPage } from './features/notices/NoticeListPage'
import { PreparationPage } from './features/preparation/PreparationPage'
import { LoginDialog } from './features/auth/LoginDialog'
import { filterSaved } from './features/notices/noticeQuery'
import { useWorkspace } from './hooks/useWorkspace'
import { useNoticeExplorer } from './hooks/useNoticeExplorer'
import { useAuth } from './hooks/useAuth'
import type { AuthState } from './types/auth'
import type { Notice } from './types/workspace'

function WorkspaceApp({ auth }: { auth: AuthState }) {
  const workspace = useWorkspace(auth.user?.id || null)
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
  const openNotice = (notice: Notice) =>
    withLogin(() => {
      setSelectedFileId(null)
      workspace.openNotice(notice)
    })
  return (
    <>
      <AppLayout
        workspaceLoading={workspace.loading}
        workspaceError={workspace.error}
        onWorkspaceRetry={workspace.reload}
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
          setSelectedFileId(null)
          explorer.updateFilters({ page: 1 })
        }}
        onNoticeSelect={openNotice}
        onFileSelect={(notice, doc) =>
          withLogin(() => {
            workspace.openNotice(notice)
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
        {workspace.activeNotice && auth.user ? (
          <PreparationPage
            uploading={workspace.uploadingNoticeIds.includes(workspace.activeNotice.id)}
            notice={workspace.activeNotice}
            documents={workspace.activeDocuments}
            selectedFileId={selectedFileId}
            onBack={workspace.closeNotice}
            onFilesSelected={(files) =>
              withLogin(() => workspace.receiveFiles(files))
            }
            onRemoveDocument={workspace.removeDocument}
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
  // Remount workspace on account changes so another user's personal files cannot remain visible.
  return <WorkspaceApp key={auth.user?.id || 'guest'} auth={auth} />
}
export default App
