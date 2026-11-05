import { useEffect, useRef, useState } from 'react'
import type { AuthState, AuthUser } from '../types/auth'

function readUser(value: unknown): AuthUser | null {
  if (typeof value !== 'object' || value === null) return null
  const candidate = value as { id?: unknown; username?: unknown; is_admin?: unknown }
  if (
    (typeof candidate.id !== 'string' && typeof candidate.id !== 'number') ||
    typeof candidate.username !== 'string'
  )
    return null
  return { id: String(candidate.id), username: candidate.username, is_admin: candidate.is_admin === true }
}

// Authentication must be confirmed by the backend; no simulated login/local token.
export function useAuth(): AuthState {
  const [user, setUser] = useState<AuthUser | null>(null)
  const [checking, setChecking] = useState(true)
  const revision = useRef(0)
  useEffect(() => {
    const controller = new AbortController()
    const initialRevision = revision.current
    fetch('/api/auth/me', { credentials: 'include', signal: controller.signal })
      .then(async (response) => {
        if (!response.ok) return null
        const data = await response.json()
        return readUser(data.user)
      })
      .then((result) => {
        if (!controller.signal.aborted && revision.current === initialRevision) setUser(result)
      })
      .catch(() => {
        /* No verified session: keep personal content hidden. */
      })
      .finally(() => {
        if (!controller.signal.aborted) setChecking(false)
      })
    return () => controller.abort()
  }, [])

  const login = async (username: string, password: string) => {
    let response: Response
    try {
      response = await fetch('/api/auth/login', {
        method: 'POST',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ username, password }),
      })
    } catch {
      throw new Error('로그인 서버에 연결할 수 없습니다.')
    }
    if (response.status === 404 || response.status === 405)
      throw new Error('로그인 API를 찾을 수 없습니다. 백엔드를 다시 실행해 주세요.')
    if (response.status === 429)
      throw new Error('로그인 요청이 많습니다. 잠시 후 다시 시도해 주세요.')
    if (!response.ok)
      throw new Error(
        response.status === 401
          ? '아이디 또는 비밀번호를 확인해 주세요.'
          : '로그인하지 못했습니다. 다시 시도해 주세요.',
      )
    const data = await response.json()
    const verified = readUser(data.user)
    if (!verified) throw new Error('로그인 응답을 확인할 수 없습니다.')
    revision.current += 1
    setUser(verified)
    setChecking(false)
  }
  const logout = async () => {
    const response = await fetch('/api/auth/logout', {
      method: 'POST',
      credentials: 'include',
    })
    if (!response.ok)
      throw new Error('로그아웃하지 못했습니다. 다시 시도해 주세요.')
    revision.current += 1
    setUser(null)
    setChecking(false)
  }
  return { user, checking, login, logout }
}
