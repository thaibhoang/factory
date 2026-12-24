import { act, screen, within } from "@testing-library/react"
import { afterEach, expect, test, vi } from "vitest"
import type { Feature } from "@/lib/api"
import { renderApp } from "@/test/render"
import { fail, held, json } from "@/test/server"

afterEach(() => void vi.useRealTimers())

function feature(id: string, patch: Partial<Feature> = {}): Feature {
  return { feature: id, request: `request of ${id}`, cost_usd: 1.5, state: "stopped", stages: [], ...patch }
}

const PROJECTS = json(["alpha", "beta"])
const ALPHA = "GET /api/projects/alpha/features"
const BETA = "GET /api/projects/beta/features"
const list = () => screen.getByRole("list", { name: "Tính năng" })
const entries = () => Array.from(list().children) as HTMLElement[]
const select = () => screen.getByRole<HTMLSelectElement>("combobox", { name: "Dự án" })

test("the navigation leads to the view, which asks for a project and keeps the choice in the address", async () => {
  const { user } = renderApp("", {
    "GET /api/projects": PROJECTS,
    "GET /api/requests": json([]),
    [ALPHA]: json([feature("FEAT-002"), feature("FEAT-001")]),
  })
  await user.click(await screen.findByRole("link", { name: "Tính năng" }))
  expect(await screen.findByText("Hãy chọn dự án để xem các tính năng.")).toBeTruthy()
  await user.selectOptions(select(), "alpha")
  const link = await screen.findByRole("link", { name: "FEAT-002" })
  expect(window.location.hash).toBe("#/features?project=alpha")
  expect(link.getAttribute("href")).toBe("#/features/alpha/FEAT-002")
  expect(entries().map((e) => within(e).getAllByRole("link")[0]!.textContent)).toEqual(["FEAT-002", "FEAT-001"])
  expect(entries()[0]!.textContent).toContain("request of FEAT-002")
  expect(entries()[0]!.textContent).toMatch(/Chi phí: 1,50\sUS\$/)
  await user.click(link)
  await screen.findByRole("heading", { level: 1, name: "FEAT-002" })
  const back = screen.getByRole("link", { name: "Về danh sách tính năng của alpha" })
  expect(back.getAttribute("href")).toBe("#/features?project=alpha")
})

test("a single project is chosen for the owner", async () => {
  renderApp("#/features", { "GET /api/projects": json(["alpha"]), [ALPHA]: json([]) })
  expect(await screen.findByText("Dự án này chưa có tính năng nào.")).toBeTruthy()
  expect(window.location.hash).toBe("#/features?project=alpha")
  expect(select().value).toBe("alpha")
})

test("each state has its word, and stages show subject, role and the request to decide", async () => {
  const stage = { subject: "T-001-01", role: null, request: null, cause: null }
  renderApp("#/features?project=alpha", {
    "GET /api/projects": PROJECTS,
    [ALPHA]: json([
      feature("FEAT-005", { state: "waiting", stages: [{ ...stage, request: "r1", cause: "approve_spec" }] }),
      feature("FEAT-004", { state: "running", stages: [{ ...stage, subject: "FEAT-004", role: "dev" }] }),
      feature("FEAT-003", { state: "queued", stages: [{ ...stage, subject: "FEAT-003", role: "qa" }] }),
      feature("FEAT-002", { state: "finished" }),
      feature("FEAT-001", { state: "stopped" }),
    ]),
  })
  await screen.findByRole("link", { name: "FEAT-005" })
  const [waiting, running, queued, finished, stopped] = entries()
  expect(waiting!.textContent).toContain("Đang chờ bạn")
  expect(waiting!.textContent).toContain("T-001-01 · không có vai trò")
  const decide = within(waiting!).getByRole("link", { name: "Duyệt đặc tả" })
  expect(decide.getAttribute("href")).toBe("#/requests/r1")
  expect(running!.textContent).toContain("Đang chạy")
  expect(running!.textContent).toContain("FEAT-004 · dev")
  expect(queued!.textContent).toContain("Đang xếp hàng")
  expect(queued!.textContent).toContain("FEAT-003 · qa")
  expect(finished!.textContent).toContain("Đã xong")
  expect(stopped!.textContent).toContain("Đã dừng")
  for (const entry of [finished!, stopped!]) expect(within(entry).queryByRole("list")).toBeNull()
})

test("a long text is cut and marked, a missing one is said, and markup stays text", async () => {
  const hostile = "<img src=x> [a](javascript:alert(1))"
  renderApp("#/features?project=alpha", {
    "GET /api/projects": PROJECTS,
    [ALPHA]: json([
      feature("FEAT-004", { request: "x".repeat(500) }),
      feature("FEAT-003", { request: "1\n2\n3\n4\n5" }),
      feature("FEAT-002", { request: null }),
      feature("FEAT-001", { request: hostile }),
    ]),
  })
  await screen.findByRole("link", { name: "FEAT-004" })
  const [long, lines, none, markup] = entries()
  expect(long!.textContent).toContain(`${"x".repeat(200)}… (đã cắt bớt)`)
  expect(long!.textContent).not.toContain("x".repeat(201))
  expect(lines!.textContent).toContain("1\n2\n3\n4… (đã cắt bớt)")
  expect(none!.textContent).toContain("Không có nội dung yêu cầu.")
  expect(markup!.textContent).toContain(hostile)
  expect(markup!.querySelector("img")).toBeNull()
  expect(markup!.querySelectorAll("a")).toHaveLength(1)
})

test("a server refusal shows its message and is not shown as empty", async () => {
  renderApp("#/features?project=gone", {
    "GET /api/projects": PROJECTS,
    "GET /api/projects/gone/features": fail(404, "not_found", "unknown project 'gone'"),
  })
  expect((await screen.findByRole("alert")).textContent).toContain("unknown project 'gone'")
  expect(screen.queryByText("Dự án này chưa có tính năng nào.")).toBeNull()
  expect(select().value).toBe("gone")
})

test("a failed project list is said", async () => {
  renderApp("#/features", { "GET /api/projects": fail(500, "internal", "no projects") })
  expect((await screen.findByRole("alert")).textContent).toContain("no projects")
  expect(screen.queryByRole("status")).toBeNull()
})

test("the list follows the server and stays, marked, when a refresh fails", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true })
  renderApp("#/features?project=alpha", {
    "GET /api/projects": PROJECTS,
    [ALPHA]: [json([feature("FEAT-001")]), json([feature("FEAT-002")]), "offline"],
  })
  await screen.findByRole("link", { name: "FEAT-001" })
  await act(() => vi.advanceTimersByTimeAsync(10_000))
  expect(await screen.findByRole("link", { name: "FEAT-002" })).toBeTruthy()
  await act(() => vi.advanceTimersByTimeAsync(10_000))
  expect((await screen.findByRole("alert")).textContent).toContain("danh sách có thể đã cũ")
  expect(screen.getByRole("link", { name: "FEAT-002" })).toBeTruthy()
})

test("the list of another project is never shown under the chosen one", async () => {
  const beta = held()
  const { user } = renderApp("#/features?project=alpha", {
    "GET /api/projects": PROJECTS,
    [ALPHA]: json([feature("FEAT-001")]),
    [BETA]: beta.reply,
  })
  await screen.findByRole("link", { name: "FEAT-001" })
  await screen.findByRole("option", { name: "beta" })
  await user.selectOptions(select(), "beta")
  await screen.findByRole("heading", { level: 1, name: "Tính năng: beta" })
  expect(screen.queryByRole("link", { name: "FEAT-001" })).toBeNull()
  expect(screen.getByRole("status").textContent).toBe("Đang tải danh sách tính năng…")
  await act(async () => beta.release(json([feature("FEAT-009")])))
  expect(await screen.findByRole("link", { name: "FEAT-009" })).toBeTruthy()
})

test("Back and forward follow the chosen project", async () => {
  const { user } = renderApp("#/features?project=alpha", {
    "GET /api/projects": PROJECTS,
    [ALPHA]: json([feature("FEAT-001")]),
    [BETA]: json([feature("FEAT-009")]),
  })
  await screen.findByRole("link", { name: "FEAT-001" })
  await screen.findByRole("option", { name: "beta" })
  await user.selectOptions(select(), "beta")
  await screen.findByRole("link", { name: "FEAT-009" })
  act(() => window.history.back())
  expect(await screen.findByRole("link", { name: "FEAT-001" })).toBeTruthy()
  expect(window.location.hash).toBe("#/features?project=alpha")
  expect(select().value).toBe("alpha")
  expect(screen.queryByRole("link", { name: "FEAT-009" })).toBeNull()
})
