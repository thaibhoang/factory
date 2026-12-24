import { useQuery } from "@tanstack/react-query"
import { act, render, screen } from "@testing-library/react"
import { afterEach, expect, test, vi } from "vitest"
import { ErrorBoundary } from "@/components/ErrorBoundary"
import { POLL } from "@/components/query"
import { useServices } from "@/components/services"
import { renderApp, SESSION } from "@/test/render"
import { fail, held, json, noContent } from "@/test/server"
import { VIEWS } from "@/views"
import { ReviewFiles } from "@/views/review/ReviewFiles"

const NO_SESSION = fail(401, "no_session", "log in first")
const inbox = VIEWS.inbox.Component

afterEach(() => {
  VIEWS.inbox.Component = inbox
  vi.useRealTimers()
})

const heading = (name: string | RegExp) => screen.findByRole("heading", { level: 1, name })
const password = () => screen.getByLabelText("Mật khẩu")

async function logIn(user: ReturnType<typeof renderApp>["user"]) {
  await user.type(password(), "secret{Enter}")
}

test("login shows the view of the address", async () => {
  const { user, server } = renderApp("#/new", { "GET /api/session": NO_SESSION })
  await heading("Đăng nhập")
  expect(screen.queryByRole("navigation")).toBeNull()
  await logIn(user)
  await heading("Yêu cầu mới")
  expect(window.location.hash).toBe("#/new")
  expect(server.calls.find((c) => c.path === "/api/login")?.body).toEqual({ password: "secret" })
})

test("a wrong password says so, and one login is sent at a time", async () => {
  const answer = held()
  const { user, server } = renderApp("", { "GET /api/session": NO_SESSION, "POST /api/login": answer.reply })
  await heading("Đăng nhập")
  await logIn(user)
  await user.type(password(), "{Enter}{Enter}")
  expect(server.count("POST /api/login")).toBe(1)
  await act(async () => answer.release(fail(401, "wrong_password", "wrong password")))
  expect(screen.getByRole("alert").textContent).toBe("Sai mật khẩuwrong password")
})

test("a blocked login counts down from Retry-After", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true })
  const { user } = renderApp("", {
    "GET /api/session": NO_SESSION,
    "POST /api/login": fail(429, "blocked", "too many attempts", null, { "Retry-After": "90" }),
  })
  await heading("Đăng nhập")
  await user.type(password(), "x")
  await user.click(screen.getByRole("button", { name: "Đăng nhập" }))
  expect(await screen.findByText(/Thử lại sau 1 phút (30|29) giây/)).toBeTruthy()
  await act(() => vi.advanceTimersByTimeAsync(60_000))
  expect(screen.getByText(/Thử lại sau (30|29|28) giây/)).toBeTruthy()
  await act(() => vi.advanceTimersByTimeAsync(31_000))
  expect(screen.getByText("Bạn có thể thử lại.")).toBeTruthy()
})

test("an unreachable server can be tried again", async () => {
  const { user } = renderApp("", { "GET /api/session": ["offline", SESSION] })
  expect((await screen.findByRole("alert")).textContent).toContain("Không nhận được câu trả lời")
  await user.click(screen.getByRole("button", { name: "Thử lại" }))
  await heading("Hộp thư")
})

test("the navigation offers the existing views and moves the focus to the heading", async () => {
  const { user } = renderApp("")
  const first = await heading("Hộp thư")
  expect(document.activeElement).not.toBe(first)
  expect(screen.getAllByRole("link").map((a) => a.textContent)).toEqual(["Hộp thư", "Tính năng", "Yêu cầu mới"])
  await user.click(screen.getByRole("link", { name: "Yêu cầu mới" }))
  const next = await heading("Yêu cầu mới")
  expect(document.activeElement).toBe(next)
  expect(screen.getByRole("link", { name: "Yêu cầu mới" }).getAttribute("aria-current")).toBe("page")
})

test("an unknown address has a way back", async () => {
  const { user } = renderApp("#/nothing")
  await heading("Không có trang này")
  await user.click(screen.getByRole("link", { name: "Về hộp thư" }))
  await heading("Hộp thư")
})

test("logout returns to login and discards typed text", async () => {
  const { user, services } = renderApp("#/new", { "POST /api/logout": noContent })
  await heading("Yêu cầu mới")
  act(() => services.workspace.editSubmission({ text: "work" }))
  await user.click(screen.getByRole("button", { name: "Đăng xuất" }))
  await heading("Đăng nhập")
  expect(services.workspace.submission().draft.text).toBe("")
})

test("a logout that fails says so and stays logged in", async () => {
  const { user } = renderApp("", {
    "GET /api/requests": json([]),
    "GET /api/projects": json([]),
    "POST /api/logout": "offline",
  })
  await heading("Hộp thư")
  await user.click(screen.getByRole("button", { name: "Đăng xuất" }))
  expect((await screen.findByRole("alert")).textContent).toContain("Chưa đăng xuất được")
  expect(screen.getByRole("navigation")).toBeTruthy()
})

test("an expired session hides loaded data, which is read anew after login", async () => {
  VIEWS.inbox.Component = function Probe() {
    const { api } = useServices()
    const { data } = useQuery({ queryKey: ["inbox"], queryFn: () => api.inbox() })
    return <p>{data ? `loaded ${data.length}` : "loading"}</p>
  }
  const again = held()
  const { user, server, services } = renderApp("", {
    "GET /api/requests": [{ status: 200, body: "[1]" }, again.reply],
    "GET /api/projects": NO_SESSION,
  })
  await screen.findByText("loaded 1")
  await act(() => services.api.projects().catch(() => undefined))
  await heading("Đăng nhập")
  expect(screen.getByText("Phiên đăng nhập đã hết hạn.")).toBeTruthy()
  expect(screen.queryByText("loaded 1")).toBeNull()
  await logIn(user)
  expect(await screen.findByText("loading")).toBeTruthy()
  expect(server.count("GET /api/requests")).toBe(2)
})

test("the files to review are listed by path, with the error", () => {
  const files = ["docs/a.txt", "b.txt"].map((path) => ({ path, text: "t", reason: null }))
  render(<ReviewFiles review={{ files, error: "git failed" }} />)
  expect(screen.getByRole("region", { name: "Tệp cần duyệt" }).textContent).toContain("git failed")
  for (const { path } of files) expect(screen.getByRole("heading", { name: path })).toBeTruthy()
})

test("an error boundary keeps a failure to its part", () => {
  vi.spyOn(console, "error").mockImplementation(() => undefined)
  const Broken = () => {
    throw new Error("broken")
  }
  render(
    <ErrorBoundary fallback={<p>source</p>}>
      <Broken />
    </ErrorBoundary>,
  )
  expect(screen.getByText("source")).toBeTruthy()
})

test("after an expiry by polling, typed text and the submit key are still there", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true })
  VIEWS.inbox.Component = function Probe() {
    const { api } = useServices()
    const { data } = useQuery({ queryKey: ["inbox"], queryFn: () => api.inbox(), ...POLL })
    return <p>{data ? `loaded ${data.length}` : "loading"}</p>
  }
  const { user, server, services } = renderApp("", {
    "GET /api/requests": [{ status: 200, body: "[1]" }, NO_SESSION, { status: 200, body: "[1,2]" }],
  })
  await screen.findByText("loaded 1")
  await act(async () => {
    services.workspace.editSubmission({ project: "p", text: "work" })
    services.workspace.editDecision("r1", { answer: "yes", budget: "2,5" })
    await services.workspace.submit("p", "work", () => Promise.reject(new Error("lost")))
  })
  const attempts = services.workspace.submission().attempts
  await act(() => vi.advanceTimersByTimeAsync(10_000))
  await heading("Đăng nhập")
  expect(screen.queryByText("loaded 1")).toBeNull()
  await logIn(user)
  await screen.findByText("loaded 2")
  expect(services.workspace.submission().draft).toEqual({ project: "p", text: "work" })
  expect(services.workspace.submission().attempts).toEqual(attempts)
  expect(services.workspace.decision("r1").draft).toMatchObject({ answer: "yes", budget: "2,5" })
  expect(server.count("GET /api/requests")).toBe(3)
})

test("logout with the session already gone discards loaded data, typed text and submit keys", async () => {
  VIEWS.inbox.Component = function Probe() {
    const { api } = useServices()
    const { data } = useQuery({ queryKey: ["inbox"], queryFn: () => api.inbox() })
    return <p>{data ? `loaded ${data.length}` : "loading"}</p>
  }
  const again = held()
  const { user, services } = renderApp("", {
    "GET /api/requests": [{ status: 200, body: "[1]" }, again.reply],
    "POST /api/logout": NO_SESSION,
  })
  await screen.findByText("loaded 1")
  await act(async () => {
    services.workspace.editSubmission({ text: "work" })
    services.workspace.editDecision("r1", { answer: "yes" })
    await services.workspace.submit("p", "work", () => Promise.reject(new Error("lost")))
  })
  await user.click(screen.getByRole("button", { name: "Đăng xuất" }))
  await heading("Đăng nhập")
  expect(screen.queryByText("Phiên đăng nhập đã hết hạn.")).toBeNull()
  expect(services.workspace.submission().draft.text).toBe("")
  expect(services.workspace.submission().attempts).toEqual([])
  expect(services.workspace.decision("r1").draft.answer).toBe("")
  await logIn(user)
  expect(await screen.findByText("loading")).toBeTruthy()
})
