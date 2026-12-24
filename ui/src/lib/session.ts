import { send, toApiError, type ApiError, type Send, type Session as Answer } from "@/lib/api"
import type { Workspace } from "@/lib/workspace"

export type SessionState =
  | { status: "checking" }
  | { status: "unreachable"; error: ApiError }
  | { status: "out"; expired: boolean }
  | { status: "in"; epoch: number }

/** Whether the owner is logged in. `epoch` grows with each login. */
export class SessionStore {
  private state: SessionState = { status: "checking" }
  private epoch = 0
  private starting: Promise<void> | null = null
  private listeners = new Set<() => void>()
  private workspace: Workspace

  constructor(workspace: Workspace) {
    this.workspace = workspace
  }

  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener)
    return () => void this.listeners.delete(listener)
  }

  snapshot = (): SessionState => this.state

  /** Find out whether there is a session; also the retry after `unreachable`. Never rejects. */
  start(): Promise<void> {
    if (this.state.status !== "checking" && this.state.status !== "unreachable") return Promise.resolve()
    this.starting ??= this.check().finally(() => (this.starting = null))
    return this.starting
  }

  private async check(): Promise<void> {
    this.set({ status: "checking" })
    try {
      await send<Answer>("GET", "/api/session")
      this.enter()
    } catch (e) {
      const error = toApiError(e)
      this.set(error.status === 401 ? { status: "out", expired: false } : { status: "unreachable", error })
    }
  }

  /** Null when logged in, else why not. */
  async login(password: string): Promise<ApiError | null> {
    try {
      await send<Answer>("POST", "/api/login", { password })
    } catch (e) {
      return toApiError(e)
    }
    this.enter()
    return null
  }

  /** Every call of a logged-in owner: a 401 ends the session it was made in, and no later one. */
  call: Send = async <T>(method: "GET" | "POST", path: string, body?: unknown): Promise<T> => {
    const epoch = this.epoch
    try {
      return await send<T>(method, path, body)
    } catch (e) {
      const current = this.state.status === "in" && this.state.epoch === epoch
      if (current && toApiError(e).status === 401) this.set({ status: "out", expired: true })
      throw e
    }
  }

  /** Null when logged out, else why not: then nothing has changed. */
  async logout(): Promise<ApiError | null> {
    try {
      await send("POST", "/api/logout")
    } catch (e) {
      const error = toApiError(e)
      if (error.status !== 401) return error
    }
    this.workspace.reset()
    this.set({ status: "out", expired: false })
    return null
  }

  private enter(): void {
    this.set({ status: "in", epoch: ++this.epoch })
  }

  private set(state: SessionState): void {
    this.state = state
    this.listeners.forEach((listener) => listener())
  }
}
