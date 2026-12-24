// What the owner typed and sent. It lives above the views and above the login screen.
import { isUnclear, toApiError, type ApiError, type Decided, type Submitted } from "@/lib/api"

export type Send<R> =
  | { state: "idle" }
  | { state: "sending"; action: string }
  | { state: "done"; action: string; result: R }
  | { state: "failed"; action: string; error: ApiError }

export type DecisionDraft = { answer: string; budget: string; approveNote: string; dismissNote: string }
export type Decision = { draft: DecisionDraft; send: Send<Decided> }
export type Attempt = { project: string; text: string; key: string; unclear: boolean }
export type Submission = {
  draft: { project: string; text: string }
  /** The result keeps the project it was sent to: the form's may change afterwards. */
  send: Send<Submitted & { project: string }>
  attempts: readonly Attempt[]
}

const NEW_DECISION: Decision = {
  draft: { answer: "", budget: "", approveNote: "", dismissNote: "" },
  send: { state: "idle" },
}
const NEW_SUBMISSION: Submission = { draft: { project: "", text: "" }, send: { state: "idle" }, attempts: [] }

function newKey(): string {
  // not randomUUID: that needs a secure context, which another `--host` is not
  const bytes = crypto.getRandomValues(new Uint8Array(16))
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("")
}

export class Workspace {
  private decisions = new Map<string, Decision>()
  private submitted = NEW_SUBMISSION
  private generation = 0 // a send that ends after a reset is dropped
  private listeners = new Set<() => void>()

  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener)
    return () => void this.listeners.delete(listener)
  }

  decision(id: string): Decision {
    return this.decisions.get(id) ?? NEW_DECISION
  }

  submission(): Submission {
    return this.submitted
  }

  editDecision(id: string, patch: Partial<DecisionDraft>): void {
    const { draft, send } = this.decision(id)
    if (send.state === "sending") return
    this.setDecision(id, { draft: { ...draft, ...patch }, send })
  }

  editSubmission(patch: Partial<Submission["draft"]>): void {
    if (this.submitted.send.state === "sending") return
    this.setSubmission({ draft: { ...this.submitted.draft, ...patch } })
  }

  /** Never rejects: the result is in `send`. `sentFields` are emptied on success. */
  async decide(
    id: string,
    action: "answer" | "approve" | "dismiss",
    sentFields: readonly (keyof DecisionDraft)[],
    call: () => Promise<Decided>,
  ): Promise<void> {
    const { draft, send } = this.decision(id)
    if (send.state === "sending" || send.state === "done") return
    if (send.state === "failed" && send.error.kind === "server" && send.error.code === "already_closed") return
    const generation = this.generation
    this.setDecision(id, { draft, send: { state: "sending", action } })
    try {
      const result = await call()
      if (generation !== this.generation) return
      const left = { ...this.decision(id).draft }
      for (const field of sentFields) left[field] = ""
      this.setDecision(id, { draft: left, send: { state: "done", action, result } })
    } catch (e) {
      if (generation !== this.generation) return
      this.setDecision(id, {
        draft: this.decision(id).draft,
        send: { state: "failed", action, error: toApiError(e) },
      })
    }
  }

  /** Never rejects. The same project and text are always sent with the same key. */
  async submit(project: string, text: string, call: (key: string, text: string) => Promise<Submitted>): Promise<void> {
    const trimmed = text.trim() // as the server compares it
    if (this.submitted.send.state === "sending" || !trimmed) return
    const action = "submit"
    let attempt = this.attempt(project, trimmed)
    let attempts = this.submitted.attempts
    if (!attempt) {
      attempt = { project, text: trimmed, key: newKey(), unclear: false }
      attempts = [...attempts, attempt]
    }
    const { key } = attempt
    const generation = this.generation
    this.setSubmission({ attempts, send: { state: "sending", action } })
    try {
      const result = await call(key, trimmed)
      if (generation !== this.generation) return
      this.setSubmission({ ...NEW_SUBMISSION, send: { state: "done", action, result: { ...result, project } } })
    } catch (e) {
      if (generation !== this.generation) return
      const error = toApiError(e)
      this.setSubmission({
        send: { state: "failed", action, error },
        // sticky: a later refusal does not prove that an earlier send created nothing
        attempts: this.submitted.attempts.map((a) =>
          a.key === key ? { ...a, unclear: a.unclear || isUnclear(error) } : a,
        ),
      })
    }
  }

  /** Sending this now may create a second feature. */
  duplicateRisk(project: string, text: string): boolean {
    return this.submitted.attempts.some((a) => a.unclear) && !this.attempt(project, text.trim())?.unclear
  }

  /** Logout: drafts, results and attempts go. */
  reset(): void {
    this.generation++
    this.decisions.clear()
    this.submitted = NEW_SUBMISSION
    this.notify()
  }

  private attempt(project: string, text: string): Attempt | undefined {
    return this.submitted.attempts.find((a) => a.project === project && a.text === text)
  }

  private setDecision(id: string, decision: Decision): void {
    this.decisions.set(id, decision)
    this.notify()
  }

  private setSubmission(patch: Partial<Submission>): void {
    this.submitted = { ...this.submitted, ...patch }
    this.notify()
  }

  private notify(): void {
    this.listeners.forEach((listener) => listener())
  }
}
