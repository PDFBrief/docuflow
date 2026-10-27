export type AuthUser = { id: string; username: string }
export type AuthState = {
  user: AuthUser | null
  checking: boolean
  login: (username: string, password: string) => Promise<void>
  logout: () => Promise<void>
}
