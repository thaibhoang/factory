import { expect, test, vi } from "vitest"
import { isUnclear, send, toApiError } from "@/lib/api"
import { createServices } from "@/lib/services"
import { fail, fakeServer, held, json, noContent } from "@/test/server"

const failure = (promise: Promise<unknown>) =>
  promise.then(
    () => expect.fail("no error"),
    (e: unknown) => toApiError(e),
  )

test("returns the JSON, and nothing for 204", async () => {
  const server = fakeServer({ "GET /a": json({ x: 1 }), "POST /b": noContent })
  expect(await send("GET", "/a")).toEqual({ x: 1 })
  expect(await send("POST", "/b", { y: 2 })).toBeUndefined()
  expect(server.calls[1]).toEqual({ method: "POST", path: "/b", body: { y: 2 } })
})

test("a server error carries code, message, data and the time to wait", async () => {
  fakeServer({ "GET /a": fail(429, "login_blocked", "wait", { n: 1 }, { "Retry-After": "60" }) })
  const error = await failure(send("GET", "/a"))
  expect(error).toMatchObject({ kind: "server", status: 429, code: "login_blocked", message: "wait" })
  expect(error).toMatchObject({ data: { n: 1 }, retryAfter: 60 })
  expect(isUnclear(error)).toBe(false)
})

test("anything else is no answer", async () => {
  fakeServer({
    "GET /offline": "offline",
    "GET /proxy": { status: 502, body: "<html>" },
    "GET /other": json({ detail: "x" }, 404),
    "GET /unreadable": { status: 200, body: "{" },
  })
  for (const [path, status] of [["/offline"], ["/proxy", 502], ["/other", 404], ["/unreadable", 200]] as const) {
    const error = await failure(send("GET", path))
    expect(error.kind).toBe("no_answer")
    expect(error.status).toBe(status)
    expect(isUnclear(error)).toBe(true)
  }
  fakeServer({ "GET /a": fail(503, "busy") })
  expect(isUnclear(await failure(send("GET", "/a")))).toBe(true)
})

test("gives up after 90 seconds", async () => {
  vi.useFakeTimers()
  fakeServer({ "GET /a": held().reply })
  const result = failure(send("GET", "/a"))
  await vi.advanceTimersByTimeAsync(90_000)
  expect((await result).kind).toBe("no_answer")
  vi.useRealTimers()
})

test("every inserted part of a path is encoded", async () => {
  const server = fakeServer()
  const { api } = createServices()
  const calls = [
    api.inbox("a&b"),
    api.request("x/y?z"),
    api.answer("r#1", { text: "t" }),
    api.submit("a/b", { key: "k", request: "t" }),
  ]
  await Promise.all(calls.map(failure))
  expect(server.calls.map((c) => c.path)).toEqual([
    "/api/requests?project=a%26b",
    "/api/requests/x%2Fy%3Fz",
    "/api/requests/r%231/answer",
    "/api/projects/a%2Fb/features",
  ])
})
