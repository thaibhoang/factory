// Calls to `factory web`: the shapes of its answers and the one place that talks to it.

export type RequestState = "open" | "answered" | "approved" | "dismissed"

export type HumanRequest = {
  id: string
  project: string
  subject: string
  role: string | null
  cause: string
  reason: string
  data: { questions?: unknown; [key: string]: unknown }
  run_id: string | null
  job_id: string | null
  state: RequestState
  created_at: string
  answer: string | null
  closed_by: string | null
  closed_at: string | null
  next_job_id: string | null
}

export type Finding = {
  id: string
  sev: "blocker" | "major" | "minor" | "nit"
  ref: string
  at: string | null
  msg: string
  rounds: number
}

/** The last handoff: the server drops empty fields. */
export type Handoff = {
  subject: string
  from: string
  to: string
  status: string
  did?: string[]
  refs?: string[]
  changed?: Record<string, string[]>
  verify?: Record<string, unknown>
  findings?: Partial<Finding>[]
  closed?: string[]
  resolves?: string[]
  open?: string[]
  next?: string
  tasks?: { id: string; title?: string; acs?: string[]; code?: string[]; after?: string[]; labels?: string[] }[]
  id?: string
  created?: string
}

export type ReviewFile = { path: string; text: string | null; reason: string | null }
export type Review = { files: ReviewFile[]; error: string | null }

export type RequestDetails = {
  request: HumanRequest
  resumes: string | null
  feature_request: string | null
  handoff: Handoff | null
  findings: Finding[]
  answers: { subject: string; questions: string[]; answer: string }[]
  cost_usd: number
  worktree: string
  to_review?: string[]
  review: Review | null
}

export type FeatureState = "waiting" | "running" | "queued" | "finished" | "stopped"

/** `request` and `cause` are set for a waiting feature only. */
export type Stage = { subject: string; role: string | null; request: string | null; cause: string | null }

export type Feature = {
  feature: string
  request: string | null
  cost_usd: number
  state: FeatureState
  stages: Stage[]
}

export type Run = {
  subject: string
  role: string
  model: string | null
  start: string
  /** null: not finished */
  end: string | null
  status: string
  handoff_status: string | null
  cost_usd: number | null
}

export type FeatureDetails = Feature & { runs: Run[]; requests: HumanRequest[] }

export type FactoryState = {
  paused: boolean
  outage: { until: string; kind: string; reason: string } | null
  jobs: { queued: number; running: number }
  running: { project: string; subject: string; role: string | null; job: string }[]
  today: { day: string | null; spent_usd: number | null; limit_usd: number | null }
}

export type Paused = { paused: boolean }
export type Session = { expires_at: string }
export type Decided = { request: string; role: string | null; job: string | null }
export type Submitted = { feature: string }
/** `data` of a 409 `already_closed`. */
export type Closed = Pick<HumanRequest, "state" | "answer" | "closed_by" | "closed_at">

export type ApiError = Error &
  (
    | { kind: "server"; status: number; code: string; message: string; data: unknown; retryAfter?: number }
    | { kind: "no_answer"; status?: number }
  )

export type Send = <T>(method: "GET" | "POST", path: string, body?: unknown) => Promise<T>

const TIMEOUT_MS = 90_000

function noAnswer(status?: number): ApiError {
  return Object.assign(new Error("no answer from the server"), { kind: "no_answer" as const, status })
}

function serverError(response: Response, body: unknown): ApiError | null {
  const error = (body as { error?: { code?: unknown; message?: unknown; data?: unknown } } | null)?.error
  if (typeof error?.code !== "string" || typeof error.message !== "string") return null
  const retry = response.headers.get("Retry-After")
  return Object.assign(new Error(error.message), {
    kind: "server" as const,
    status: response.status,
    code: error.code,
    data: error.data ?? null,
    retryAfter: retry && /^\d+$/.test(retry) ? Number(retry) : undefined,
  })
}

export function isApiError(e: unknown): e is ApiError {
  return e instanceof Error && "kind" in e && (e.kind === "server" || e.kind === "no_answer")
}

export function toApiError(e: unknown): ApiError {
  return isApiError(e) ? e : noAnswer()
}

/** It is not known whether the server did what was asked. */
export function isUnclear(e: ApiError): boolean {
  return e.kind === "no_answer" || e.status >= 500
}

export const send: Send = async <T>(method: "GET" | "POST", path: string, body?: unknown): Promise<T> => {
  const abort = new AbortController()
  const timer = setTimeout(() => abort.abort(), TIMEOUT_MS)
  let status: number | undefined
  try {
    const response = await fetch(path, {
      method,
      signal: abort.signal,
      ...(body === undefined ? {} : { headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }),
    })
    status = response.status
    if (status === 204) return undefined as T
    const answer: unknown = await response.json()
    if (response.ok) return answer as T
    throw serverError(response, answer) ?? noAnswer(status)
  } catch (e) {
    throw isApiError(e) ? e : noAnswer(status)
  } finally {
    clearTimeout(timer)
  }
}

/** A path with every inserted part encoded. */
export function path(literals: TemplateStringsArray, ...parts: string[]): string {
  return String.raw({ raw: literals }, ...parts.map(encodeURIComponent))
}
