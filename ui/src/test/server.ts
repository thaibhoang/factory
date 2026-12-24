// A fake `factory web`: `fetch` answered by "METHOD /path".
import { vi } from "vitest"

export type Reply = { status: number; body?: string; headers?: Record<string, string> } | "offline"
export type Answer = Reply | Promise<Reply>
export type Call = { method: string; path: string; body: unknown }

export function json(body: unknown, status = 200): Reply {
  return { status, body: JSON.stringify(body), headers: { "Content-Type": "application/json" } }
}

export function fail(
  status: number,
  code: string,
  message = code,
  data: unknown = null,
  headers: Record<string, string> = {},
): Reply {
  return { status, body: JSON.stringify({ error: { code, message, data } }), headers }
}

export const noContent: Reply = { status: 204 }

/** An answer the test sends when it wants to. */
export function held() {
  let release!: (reply: Reply) => void
  const reply = new Promise<Reply>((resolve) => (release = resolve))
  return { reply, release }
}

/** Replaces `fetch`. The answers of a route are used in order; the last one stays. */
export function fakeServer(routes: Record<string, Answer | Answer[]> = {}) {
  const queues = new Map<string, Answer[]>()
  const calls: Call[] = []
  const on = (route: string, ...answers: Answer[]) => void queues.set(route, answers)
  for (const [route, answers] of Object.entries(routes)) on(route, ...[answers].flat())

  vi.stubGlobal("fetch", async (path: string, init: RequestInit = {}) => {
    const method = init.method ?? "GET"
    calls.push({ method, path, body: typeof init.body === "string" ? JSON.parse(init.body) : undefined })
    const queue = queues.get(`${method} ${path}`)
    const answer = (queue && queue.length > 1 ? queue.shift() : queue?.[0]) ?? fail(404, "not_found", "no such route")
    const reply = await new Promise<Reply>((resolve, reject) => {
      init.signal?.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")))
      void Promise.resolve(answer).then(resolve)
    })
    if (reply === "offline") throw new TypeError("Failed to fetch")
    return new Response(reply.body ?? null, { status: reply.status, headers: reply.headers })
  })

  /** How often a route was called. */
  const count = (route: string) => calls.filter((c) => `${c.method} ${c.path}` === route).length
  return { on, calls, count }
}
