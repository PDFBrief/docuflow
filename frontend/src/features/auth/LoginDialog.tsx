import { useEffect, useRef, useState } from 'react'
import { Button } from '../../components/common/Button'
import { Icon } from '../../components/common/Icon'

type Props = {
  onClose: () => void
  onLogin: (username: string, password: string) => Promise<void>
}
export function LoginDialog({ onClose, onLogin }: Props) {
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [pending, setPending] = useState(false)
  const [error, setError] = useState('')
  const dialog = useRef<HTMLDivElement>(null)
  const closeRef = useRef(onClose)
  useEffect(() => {
    closeRef.current = onClose
  }, [onClose])
  useEffect(() => {
    const previous = document.activeElement as HTMLElement | null
    const oldOverflow = document.body.style.overflow
    document.body.style.overflow = 'hidden'
    dialog.current?.querySelector<HTMLInputElement>('input')?.focus()
    const keydown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') closeRef.current()
      if (event.key !== 'Tab') return
      const nodes = Array.from(
        dialog.current?.querySelectorAll<HTMLElement>(
          'button:not(:disabled),input:not(:disabled)',
        ) || [],
      )
      if (event.shiftKey && document.activeElement === nodes[0]) {
        event.preventDefault()
        nodes.at(-1)?.focus()
      } else if (!event.shiftKey && document.activeElement === nodes.at(-1)) {
        event.preventDefault()
        nodes[0]?.focus()
      }
    }
    document.addEventListener('keydown', keydown)
    return () => {
      document.body.style.overflow = oldOverflow
      document.removeEventListener('keydown', keydown)
      previous?.focus()
    }
  }, [])
  return (
    <div
      className="login-overlay"
      onClick={(event) => {
        if (event.target === event.currentTarget) onClose()
      }}
    >
      <div
        ref={dialog}
        className="login-dialog"
        role="dialog"
        aria-modal="true"
        aria-labelledby="login-title"
      >
        <Button
          className="icon-button login-close"
          aria-label="로그인 창 닫기"
          onClick={onClose}
        >
          <Icon name="close" />
        </Button>
        <span className="login-symbol">
          <Icon name="file" size={25} />
        </span>
        <h2 id="login-title">내 서류 준비를 시작하세요</h2>
        <p>로그인하면 공고별로 서류를 모으고 정리할 수 있어요.</p>
        <form
          onSubmit={async (event) => {
            event.preventDefault()
            setPending(true)
            setError('')
            try {
              await onLogin(username.trim(), password)
              onClose()
            } catch (reason) {
              setError(
                reason instanceof Error
                  ? reason.message
                  : '로그인하지 못했습니다.',
              )
            } finally {
              setPending(false)
            }
          }}
        >
          <label htmlFor="login-username">아이디</label>
          <input
            id="login-username"
            autoComplete="username"
            value={username}
            onChange={(e) => setUsername(e.target.value)}
            maxLength={64}
            required
            disabled={pending}
            placeholder="아이디를 입력해 주세요"
          />
          <label htmlFor="login-password">비밀번호</label>
          <input
            id="login-password"
            type="password"
            maxLength={1024}
            autoComplete="current-password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            required
            disabled={pending}
            placeholder="비밀번호를 입력해 주세요"
          />
          {error && (
            <p className="login-error" role="alert">
              {error}
            </p>
          )}
          <Button
            className="explorer-button filled login-submit"
            type="submit"
            disabled={pending}
          >
            {pending ? '로그인 중…' : '로그인'}
          </Button>
        </form>
        <small>
          개인 자료는 로그인한 계정의 작업 공간에서만 표시됩니다.
        </small>
      </div>
    </div>
  )
}
