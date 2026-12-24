import { act, screen, within } from "@testing-library/react"
import { afterEach, expect, test, vi } from "vitest"
import type { FeatureDetails, HumanRequest, Run } from "@/lib/api"
import { renderApp } from "@/test/render"
import { fail, held, json } from "@/test/server"

afterEach(() => void vi.useRealTimers())

const GET = "GET /api/projects/alpha/features/FEAT-001"
const AT = "#/features/alpha/FEAT-001"

function details(patch: Partial<FeatureDetails> = {}): FeatureDetails {
  return {
    feature: "FEAT-001",
    request: "the request",
    cost_usd: 2,
    state: "stopped",
    stages: [],
    runs: [],
    requests: [],
    ...patch,
  }
}

function run(patch: Partial<Run> = {}): Run {
  return {
    subject: "FEAT-001",
    role: "ba",
    model: "model-x",
    start: "2026-12-01T10:00:00Z",
    end: "2026-12-01T10:02:05Z",
    status: "ok",
    handoff_status: "ready_for_review",
    cost_usd: 0.5,
    ...patch,
  }
}

function request(patch: Partial<HumanRequest> = {}): HumanRequest {
  return {
    id: "r1",
    project: "alpha",
    subject: "FEAT-001",
    role: null,
    cause: "approve_spec",
    reason: "the reason",
    data: {},
    run_id: null,
    job_id: null,
    state: "open",
    created_at: "2026-12-01T11:00:00Z",
    answer: null,
    closed_by: null,
    closed_at: null,
    next_job_id: null,
    ...patch,
  }
}

const entries = () => Array.from(screen.getByRole("list", { name: "Dòng thời gian" }).children) as HTMLElement[]
/** The value under a label. */
const value = (entry: HTMLElement, label: string) => within(entry).getByText(label).nextElementSibling!.textContent

test("the page has the full request, the state with its stages and the cost", async () => {
  const text = `${"x".repeat(500)}\n2\n3\n4\n5`
  renderApp(AT, {
    [GET]: json(
      details({
        request: text,
        state: "waiting",
        stages: [{ subject: "T-001-01", role: "dev", request: "r1", cause: "approve_spec" }],
      }),
    ),
  })
  await screen.findByText("Đang chờ bạn")
  expect(screen.getByRole("heading", { level: 1 }).textContent).toBe("FEAT-001")
  const main = screen.getByRole("main").textContent
  expect(main).toContain(text)
  expect(main).toContain("alpha")
  expect(main).toMatch(/2,00\sUS\$/)
  expect(main).toContain("T-001-01 · dev")
  expect(screen.getByRole("link", { name: "Duyệt đặc tả" }).getAttribute("href")).toBe("#/requests/r1")
  expect(screen.getByText("Chưa có lượt chạy hay yêu cầu nào.")).toBeTruthy()
})

test("one timeline mixes runs and requests, oldest first", async () => {
  const unended = { end: null, status: "running", model: null, handoff_status: null, cost_usd: null }
  renderApp(AT, {
    [GET]: json(
      details({
        runs: [run(), run({ role: "dev", start: "2026-12-01T12:00:00Z", ...unended })],
        requests: [
          request({ id: "r2", created_at: "2026-12-01T13:00:00Z", cause: "max_visits" }),
          request({ state: "answered", answer: "go on", closed_by: "owner", closed_at: "2026-12-01T11:30:00Z" }),
        ],
      }),
    ),
  })
  await screen.findByRole("list", { name: "Dòng thời gian" })
  const [first, closed, unfinished, open] = entries()

  expect(value(first!, "Đối tượng")).toBe("FEAT-001")
  expect(value(first!, "Vai trò")).toBe("ba")
  expect(value(first!, "Mô hình")).toBe("model-x")
  expect(value(first!, "Bắt đầu")).not.toBe("")
  expect(value(first!, "Thời lượng")).toBe("2 phút 5 giây")
  expect(value(first!, "Trạng thái lượt chạy")).toBe("ok")
  expect(value(first!, "Trạng thái bàn giao")).toBe("ready_for_review")
  expect(value(first!, "Chi phí")).toMatch(/0,50/)

  expect(value(closed!, "Loại")).toBe("Duyệt đặc tả")
  expect(value(closed!, "Trạng thái")).toBe("Đã trả lời")
  expect(value(closed!, "Lý do")).toBe("the reason")
  expect(value(closed!, "Câu trả lời hoặc ghi chú")).toBe("go on")
  expect(value(closed!, "Người quyết định")).toBe("owner")
  expect(value(closed!, "Đóng lúc")).not.toBe("")
  expect(within(closed!).queryByRole("link")).toBeNull()

  expect(value(unfinished!, "Vai trò")).toBe("dev")
  expect(value(unfinished!, "Thời lượng")).toBe("Chưa kết thúc")
  expect(value(unfinished!, "Chi phí")).toBe("Chưa kết thúc")
  expect(value(unfinished!, "Trạng thái lượt chạy")).toBe("Chưa kết thúc")
  expect(value(unfinished!, "Trạng thái bàn giao")).toBe("Không có")
  expect(unfinished!.textContent).not.toContain("running")

  expect(within(open!).getByRole("link", { name: "Mở yêu cầu" }).getAttribute("href")).toBe("#/requests/r2")
  expect(within(open!).queryByText("Người quyết định")).toBeNull()
})

test("a request without a run appears, and markup stays text", async () => {
  const hostile = "<img src=x> [a](javascript:alert(1)) https://example.test"
  const closed = { state: "dismissed" as const, reason: hostile, answer: hostile, closed_by: hostile }
  renderApp(AT, { [GET]: json(details({ request: hostile, requests: [request(closed)] })) })
  await screen.findByRole("list", { name: "Dòng thời gian" })
  expect(entries()).toHaveLength(1)
  expect(value(entries()[0]!, "Lý do")).toBe(hostile)
  const main = screen.getByRole("main")
  expect(main.querySelector("img")).toBeNull()
  // the way back only
  expect(within(main).getAllByRole("link")).toHaveLength(1)
})

test.each(["unknown project 'alpha'", "no feature 'FEAT-001' in project 'alpha'"])("shows %s", async (message) => {
  renderApp(AT, { [GET]: fail(404, "not_found", message) })
  expect((await screen.findByRole("alert")).textContent).toContain(message)
  expect(screen.queryByRole("status")).toBeNull()
})

test("the page follows the server and stays, marked, when a refresh fails", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true })
  renderApp(AT, { [GET]: [json(details()), json(details({ state: "finished" })), "offline"] })
  await screen.findByText("Đã dừng")
  await act(() => vi.advanceTimersByTimeAsync(10_000))
  expect(await screen.findByText("Đã xong")).toBeTruthy()
  await act(() => vi.advanceTimersByTimeAsync(10_000))
  expect((await screen.findByRole("alert")).textContent).toContain("nội dung có thể đã cũ")
  expect(screen.getByText("Đã xong")).toBeTruthy()
})

test("another feature's data is never shown under this one", async () => {
  const other = held()
  renderApp(AT, { [GET]: json(details()), "GET /api/projects/alpha/features/FEAT-002": other.reply })
  await screen.findByText("the request")
  act(() => {
    window.location.hash = "#/features/alpha/FEAT-002"
  })
  await screen.findByRole("heading", { level: 1, name: "FEAT-002" })
  expect(screen.queryByText("the request")).toBeNull()
  await act(async () => other.release(json(details({ feature: "FEAT-002", request: "second" }))))
  expect(await screen.findByText("second")).toBeTruthy()
})
