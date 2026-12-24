import { act, screen, within } from "@testing-library/react"
import { afterEach, expect, test, vi } from "vitest"
import type { FactoryState } from "@/lib/api"
import { renderApp } from "@/test/render"
import { fail, held, json } from "@/test/server"

afterEach(() => void vi.useRealTimers())

const GET = "GET /api/state"
const PAUSE = "POST /api/pause"
const RESUME = "POST /api/resume"
const OUTAGE = { until: "2026-12-01T10:00:00Z", kind: "api", reason: "<a href=x>overloaded</a>" }

function state(patch: Partial<FactoryState> = {}) {
  return json({
    paused: false,
    outage: null,
    jobs: { queued: 0, running: 0 },
    running: [],
    today: { day: "2026-12-01", spent_usd: 1, limit_usd: 300 },
    ...patch,
  })
}

const area = () => within(screen.getByRole("region", { name: "Trạng thái nhà máy" }))
const button = (name: string) => area().queryByRole("button", { name }) as HTMLButtonElement | null
const tick = () => act(() => vi.advanceTimersByTimeAsync(10_000))

test.each(["#/inbox", "#/features", "#/new", "#/nowhere"])("the state is shown on %s", async (address) => {
  renderApp(address, {
    [GET]: state({
      jobs: { queued: 3, running: 1 },
      running: [{ project: "alpha", subject: "T-001-01", role: "dev", job: "j1" }],
    }),
  })
  await screen.findByText("Nhà máy không tạm dừng")
  const text = screen.getByRole("region", { name: "Trạng thái nhà máy" }).textContent
  expect(text).toContain("Việc đang chạy: 1 · Việc đang xếp hàng: 3")
  expect(text).toMatch(/Chi hôm nay: 1,00\sUS\$ · Giới hạn ngày: 300,00\sUS\$/)
  expect(text).toContain("alpha · T-001-01 · dev")
  expect(area().getByText("Xem các việc đang chạy").closest("details")!.open).toBe(false)
  expect(button("Tạm dừng")).toBeTruthy()
  expect(button("Chạy tiếp")).toBeNull()
})

test.each([
  [{ spent_usd: 1, limit_usd: null }, /Chi hôm nay: 1,00\sUS\$ · Giới hạn ngày: không giới hạn/],
  [{ spent_usd: null, limit_usd: null }, /Không có dữ liệu chi phí/],
])("money without a limit or without data: %o", async (money, shown) => {
  renderApp("#/new", { [GET]: state({ today: { day: null, ...money } }) })
  expect(await screen.findByText(shown)).toBeTruthy()
})

test("an outage shows its reason as plain text and offers both actions", async () => {
  renderApp("#/new", { [GET]: state({ outage: OUTAGE }) })
  await screen.findByText(OUTAGE.reason)
  expect(area().queryByRole("link")).toBeNull()
  expect(area().getByText(/sẽ thử lại lúc .*26/)).toBeTruthy()
  expect(area().getByText(/kết thúc việc chờ do sự cố/)).toBeTruthy()
  expect(button("Tạm dừng")).toBeTruthy()
  expect(button("Chạy tiếp")).toBeTruthy()
})

test("the login screen shows no state", async () => {
  const { server } = renderApp("", { "GET /api/session": fail(401, "unauthorized") })
  await screen.findByLabelText("Mật khẩu")
  expect(screen.queryByRole("region", { name: "Trạng thái nhà máy" })).toBeNull()
  expect(server.count(GET)).toBe(0)
})

test("an unknown state offers nothing; an old one stays usable and is marked", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true })
  renderApp("#/new", { [GET]: [fail(500, "internal", "boom"), state(), fail(500, "internal", "boom")] })
  await screen.findByText("Không rõ trạng thái nhà máy")
  expect(area().queryByRole("button")).toBeNull()
  expect(area().queryByText(/Việc đang chạy/)).toBeNull()
  await tick()
  await screen.findByText("Nhà máy không tạm dừng")
  await tick()
  await screen.findByText("Chưa cập nhật được trạng thái, nội dung có thể đã cũ")
  expect(area().getByText("Nhà máy không tạm dừng")).toBeTruthy()
  expect(button("Tạm dừng")!.disabled).toBe(false)
})

test("a double click pauses once, and an older read does not replace the newer state", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true })
  const old = held()
  const sent = held()
  const { user, server } = renderApp("#/new", {
    [GET]: [state({ outage: OUTAGE }), old.reply, state({ paused: true })],
    [PAUSE]: sent.reply,
  })
  await screen.findByText("Nhà máy không tạm dừng")
  await tick() // a read is now under way
  await user.dblClick(button("Tạm dừng")!)
  expect(area().getByRole("status").textContent).toBe("Đang gửi…")
  expect(button("Tạm dừng")!.disabled).toBe(true)
  expect(button("Chạy tiếp")!.disabled).toBe(true)
  await act(async () => sent.release(json({ paused: true })))
  await screen.findByText("Nhà máy đang tạm dừng")
  await act(async () => old.release(state()))
  expect(area().getByText("Nhà máy đang tạm dừng")).toBeTruthy()
  expect(area().getByRole("status").textContent).toBe("Đã tạm dừng.")
  expect(server.count(PAUSE)).toBe(1)
  expect(button("Tạm dừng")).toBeNull()
})

test("resume is sent to its endpoint", async () => {
  const { user, server } = renderApp("#/new", {
    [GET]: [state({ paused: true }), state()],
    [RESUME]: json({ paused: false }),
  })
  await user.click(await screen.findByRole("button", { name: "Chạy tiếp" }))
  await screen.findByText("Nhà máy không tạm dừng")
  expect(area().getByRole("status").textContent).toBe("Đã cho chạy tiếp.")
  expect(server.count(RESUME)).toBe(1)
})

test.each([
  ["a refusal", fail(409, "refused", "this queue cannot pause"), "this queue cannot pause"],
  ["no answer", "offline" as const, /Không nhận được câu trả lời/],
])("after %s the state is read again and nothing is sent again", async (_, reply, shown) => {
  const { user, server } = renderApp("#/new", { [GET]: state(), [PAUSE]: reply })
  await screen.findByText("Nhà máy không tạm dừng")
  const reads = server.count(GET)
  await user.click(button("Tạm dừng")!)
  await screen.findByText("Chưa tạm dừng được")
  expect(area().getByText(shown)).toBeTruthy()
  expect(area().getByText("Nhà máy không tạm dừng")).toBeTruthy()
  expect(server.count(GET)).toBe(reads + 1)
  expect(server.count(PAUSE)).toBe(1)
})

test("a 401 leads to the login and the action is not sent again", async () => {
  const { user, server } = renderApp("#/new", { [GET]: state(), [PAUSE]: fail(401, "unauthorized") })
  await user.click(await screen.findByRole("button", { name: "Tạm dừng" }))
  await user.type(await screen.findByLabelText("Mật khẩu"), "a password")
  await user.keyboard("{Enter}")
  await screen.findByText("Nhà máy không tạm dừng")
  expect(server.count(PAUSE)).toBe(1)
})

test.each([null, OUTAGE])("a paused factory offers only resume (outage: %o)", async (outage) => {
  renderApp("#/new", { [GET]: state({ paused: true, outage }) })
  await screen.findByText("Nhà máy đang tạm dừng")
  expect(button("Chạy tiếp")).toBeTruthy()
  expect(button("Tạm dừng")).toBeNull()
})

test("a failed resume keeps the state, is not sent again, and a missing role is said", async () => {
  const { user, server } = renderApp("#/new", {
    [GET]: state({
      paused: true,
      jobs: { queued: 0, running: 1 },
      running: [{ project: "alpha", subject: "T-001-01", role: null, job: "j1" }],
      today: { day: "2026-12-01", spent_usd: null, limit_usd: 300 },
    }),
    [RESUME]: fail(409, "refused", "this queue cannot resume"),
  })
  await user.click(await screen.findByRole("button", { name: "Chạy tiếp" }))
  await screen.findByText("Chưa cho chạy tiếp được")
  expect(area().getByText("this queue cannot resume")).toBeTruthy()
  expect(area().getByText("Nhà máy đang tạm dừng")).toBeTruthy()
  expect(area().getByText("alpha · T-001-01 · không có vai trò")).toBeTruthy()
  expect(area().getByText(/Chi hôm nay: không có dữ liệu · Giới hạn ngày: 300,00/)).toBeTruthy()
  expect(server.count(RESUME)).toBe(1)
})
