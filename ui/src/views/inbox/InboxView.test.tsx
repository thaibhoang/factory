import { act, screen, within } from "@testing-library/react"
import { afterEach, expect, test, vi } from "vitest"
import type { HumanRequest } from "@/lib/api"
import { renderApp } from "@/test/render"
import { fail, held, json } from "@/test/server"

afterEach(() => void vi.useRealTimers())

function request(id: string, patch: Partial<HumanRequest> = {}): HumanRequest {
  return {
    id,
    project: "alpha",
    subject: "FEAT-001",
    role: null,
    cause: "approve_spec",
    reason: `reason of ${id}`,
    data: {},
    run_id: null,
    job_id: null,
    state: "open",
    created_at: new Date(Date.now() - 2 * 3_600_000).toISOString(),
    answer: null,
    closed_by: null,
    closed_at: null,
    next_job_id: null,
    ...patch,
  }
}

const PROJECTS = json(["alpha", "beta"])
const entries = () => screen.queryAllByRole("listitem")
const select = () => screen.getByRole<HTMLSelectElement>("combobox", { name: "Dự án" })

test("requests are listed in the server's order with what each is about", async () => {
  renderApp("", {
    "GET /api/projects": PROJECTS,
    "GET /api/requests": json([
      request("r2", { subject: "T-003-01", cause: "brand_new", reason: "<b>bold</b>\nsecond" }),
      request("r1", { project: "beta" }),
    ]),
  })
  await screen.findByRole("link", { name: "brand_new: T-003-01" })
  const [first, second] = entries()
  expect(first!.textContent).toContain("Dự án alpha · Tính năng FEAT-003 · 2 giờ trước")
  expect(first!.textContent).toContain("<b>bold</b>\nsecond")
  expect(first!.querySelector("b")).toBeNull()
  expect(second!.textContent).toContain("reason of r1")
  expect(second!.textContent).not.toContain("Tính năng")
  const link = within(second!).getByRole("link", { name: "Duyệt đặc tả: FEAT-001" })
  expect(link.getAttribute("href")).toBe("#/requests/r1")
})

test("loading, empty and failed look different", async () => {
  const answer = held()
  renderApp("", { "GET /api/projects": PROJECTS, "GET /api/requests": answer.reply })
  expect(await screen.findByText("Đang tải hộp thư…")).toBeTruthy()
  await act(async () => answer.release(json([])))
  expect(await screen.findByText("Không có yêu cầu nào đang chờ.")).toBeTruthy()
  expect(screen.queryByRole("status")).toBeNull()
  expect(screen.queryByRole("alert")).toBeNull()
})

test("a failed load says so, and is not shown as empty", async () => {
  renderApp("", { "GET /api/projects": PROJECTS, "GET /api/requests": fail(500, "internal", "broken") })
  expect((await screen.findByRole("alert")).textContent).toBe("Không tải được hộp thưbroken")
  expect(screen.queryByText("Không có yêu cầu nào đang chờ.")).toBeNull()
})

test("the list follows the server, and stays when a refresh fails", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true })
  renderApp("", {
    "GET /api/projects": PROJECTS,
    "GET /api/requests": [json([request("r1")]), json([request("r2")]), "offline", json([])],
  })
  await screen.findByText("reason of r1")
  await act(() => vi.advanceTimersByTimeAsync(10_000))
  expect(await screen.findByText("reason of r2")).toBeTruthy()
  expect(screen.queryByText("reason of r1")).toBeNull()
  await act(() => vi.advanceTimersByTimeAsync(10_000))
  expect((await screen.findByRole("alert")).textContent).toContain("danh sách có thể đã cũ")
  expect(screen.getByText("reason of r2")).toBeTruthy()
  await act(() => vi.advanceTimersByTimeAsync(10_000))
  expect(await screen.findByText("Không có yêu cầu nào đang chờ.")).toBeTruthy()
  expect(screen.queryByRole("alert")).toBeNull()
})

test("choosing a project changes the address and never shows the other list", async () => {
  const beta = held()
  const { user, server } = renderApp("", {
    "GET /api/projects": PROJECTS,
    "GET /api/requests": json([request("r1")]),
    "GET /api/requests?project=beta": beta.reply,
  })
  await screen.findByText("reason of r1")
  await screen.findByRole("option", { name: "beta" })
  await user.selectOptions(select(), "beta")
  await screen.findByRole("heading", { level: 1, name: "Hộp thư: beta" })
  expect(window.location.hash).toBe("#/inbox?project=beta")
  expect(screen.queryByText("reason of r1")).toBeNull()
  expect(screen.getByRole("status")).toBeTruthy()
  await act(async () => beta.release(json([request("r2", { project: "beta" })])))
  expect(await screen.findByText("reason of r2")).toBeTruthy()
  expect(server.count("GET /api/requests?project=beta")).toBe(1)
  await user.selectOptions(select(), "")
  await screen.findByText("reason of r1")
  expect(window.location.hash).toBe("#/inbox")
})

test("an unknown project of the address stays chosen", async () => {
  renderApp("#/inbox?project=gone", { "GET /api/projects": PROJECTS, "GET /api/requests?project=gone": json([]) })
  await screen.findByRole("option", { name: "beta" })
  expect(select().value).toBe("gone")
})

test("a failed project list does not hide the inbox", async () => {
  renderApp("", {
    "GET /api/projects": fail(500, "internal", "no projects"),
    "GET /api/requests": json([request("r1")]),
  })
  expect((await screen.findByRole("alert")).textContent).toContain("no projects")
  expect(await screen.findByText("reason of r1")).toBeTruthy()
})

test("hostile text in a reason is shown as text and makes no element", async () => {
  const reason = '<script>alert(1)</script> <img src=x onerror=alert(1)> [a](javascript:alert(1)) ![b](data:,x)'
  renderApp("", { "GET /api/projects": PROJECTS, "GET /api/requests": json([request("r1", { reason })]) })
  await screen.findByRole("link", { name: "Duyệt đặc tả: FEAT-001" })
  const [entry] = entries()
  expect(entry!.textContent).toContain(reason)
  expect(entry!.querySelector("script, img")).toBeNull()
  expect(entry!.querySelectorAll("a")).toHaveLength(1)
})
