import { act, screen, waitFor, within } from "@testing-library/react"
import { afterEach, beforeEach, expect, test, vi } from "vitest"
import type { HumanRequest, RequestDetails } from "@/lib/api"
import { renderApp } from "@/test/render"
import { fail, held, json } from "@/test/server"

beforeEach(() => {
  // jsdom has no modal dialogs
  HTMLDialogElement.prototype.showModal = function () {
    this.open = true
  }
  HTMLDialogElement.prototype.close = function () {
    this.open = false
  }
})
afterEach(() => void vi.useRealTimers())

function details(patch: Partial<HumanRequest> = {}, rest: Partial<RequestDetails> = {}): RequestDetails {
  return {
    request: {
      id: "r1",
      project: "alpha",
      subject: "T-003-01",
      role: "dev",
      cause: "needs_human",
      reason: "why it stopped",
      data: {},
      run_id: null,
      job_id: null,
      state: "open",
      created_at: "2026-12-01T10:00:00Z",
      answer: null,
      closed_by: null,
      closed_at: null,
      next_job_id: null,
      ...patch,
    },
    resumes: "dev",
    feature_request: "build it",
    handoff: null,
    findings: [],
    answers: [],
    cost_usd: 1.5,
    worktree: "/tmp/wt",
    review: null,
    ...rest,
  }
}

const CLOSED = { state: "dismissed", answer: "solved by hand", closed_by: "cli", closed_at: "2026-12-02T10:00:00Z" }
const GET = "GET /api/requests/r1"
const ANSWER = "POST /api/requests/r1/answer"
const APPROVE = "POST /api/requests/r1/approve"
const DISMISS = "POST /api/requests/r1/dismiss"
const DECIDED = json({ request: "r1", role: "qa", job: "job-7" })

const box = (name: RegExp) => screen.getByRole<HTMLTextAreaElement>("textbox", { name })
const answerBox = () => box(/^Câu trả lời$/)
const budgetBox = () => box(/^Ngân sách/)
const button = (name: string) => screen.getByRole<HTMLButtonElement>("button", { name })
const noActions = () => {
  for (const name of ["Gửi câu trả lời", "Duyệt đặc tả", "Bỏ qua yêu cầu"]) {
    expect(screen.queryByRole("button", { name })).toBeNull()
  }
}
const loaded = () => screen.findByRole("heading", { level: 2, name: "Lý do" })
const go = (hash: string) =>
  act(async () => {
    window.location.hash = hash
    window.dispatchEvent(new HashChangeEvent("hashchange"))
  })

test("the page has what is needed to decide, all of it as text", async () => {
  const hostile = "<img src=x onerror=alert(1)> [a](javascript:alert(1))"
  const { container } = renderApp("#/requests/r1", {
    [GET]: json(
      details(
        { reason: hostile, data: { questions: ["which way?"] } },
        {
          handoff: { subject: "T-003-01", from: "dev", to: "human", status: "needs_human", did: ["half of it"] },
          findings: [{ id: "F9", sev: "major", ref: "AC1", at: "a.py:3", msg: "broken here", rounds: 2 }],
          answers: [{ subject: "FEAT-003", questions: ["before?"], answer: "yes, before" }],
        },
      ),
    ),
  })
  await loaded()
  expect(screen.getByRole("heading", { level: 1, name: "Cần người quyết định: T-003-01" })).toBeTruthy()
  const text = container.textContent
  for (const part of ["alpha", "Bước đã dừngdev", "Bước sẽ tiếp tục", hostile, "which way?", "build it", "half of it"]) {
    expect(text).toContain(part)
  }
  for (const part of ["broken here", "F9 · major · AC1 · a.py:3", "before?", "yes, before", "1,50"]) {
    expect(text).toContain(part)
  }
  expect(container.querySelector("img, a[href^='javascript']")).toBeNull()
})

test("an unknown id shows the server's message", async () => {
  renderApp("#/requests/nope", { "GET /api/requests/nope": fail(404, "not_found", "no request 'nope'") })
  expect((await screen.findByRole("alert")).textContent).toBe("Không tải được yêu cầuno request 'nope'")
  noActions()
})

test.each(["open", "approved"] as const)("an %s spec request shows the files to review", async (state) => {
  const files = ["docs/a.txt", "docs/b.txt"].map((path) => ({ path, text: "x", reason: null }))
  renderApp("#/requests/r1", {
    [GET]: json(details({ cause: "approve_spec", state }, { review: { files, error: null } })),
  })
  const section = await screen.findByRole("region", { name: "Tệp cần duyệt" })
  for (const { path } of files) expect(within(section).getByRole("heading", { name: path })).toBeTruthy()
})

test("an error of the files is shown, and other causes have no such section", async () => {
  renderApp("#/requests/r1", {
    [GET]: json(details({ cause: "approve_spec" }, { review: { files: [], error: "git failed" } })),
    "GET /api/requests/r2": json(details({ id: "r2" })),
  })
  const section = await screen.findByRole("region", { name: "Tệp cần duyệt" })
  expect(section.textContent).toContain("git failed")
  expect(button("Duyệt đặc tả")).toBeTruthy()
  await go("#/requests/r2")
  await loaded()
  expect(screen.queryByRole("region", { name: "Tệp cần duyệt" })).toBeNull()
  expect(screen.queryByRole("button", { name: "Duyệt đặc tả" })).toBeNull()
})

test("an answer is sent once, also after a double click, and the result is shown", async () => {
  const reply = held()
  const { user, server } = renderApp("#/requests/r1", {
    [GET]: [json(details()), json(details({ state: "answered", answer: "go on", closed_by: "human" }))],
    [ANSWER]: reply.reply,
  })
  await loaded()
  await user.type(answerBox(), "go on")
  await user.type(budgetBox(), " 2,50 ")
  await user.dblClick(button("Gửi câu trả lời"))
  expect(screen.getByRole("status").textContent).toBe("Đang gửi…")
  expect(answerBox().readOnly).toBe(true)
  await act(async () => reply.release(DECIDED))
  expect((await screen.findByRole("status")).textContent).toContain("Vai trò tiếp tục: qaCông việc: job-7")
  expect(await screen.findByRole("heading", { name: "Yêu cầu đã đóng" })).toBeTruthy()
  expect(server.count(ANSWER)).toBe(1)
  expect(server.calls.find((c) => c.method === "POST")!.body).toEqual({ text: "go on", add_budget: 2.5 })
  expect(server.count(GET)).toBe(2)
  expect(screen.queryByRole("textbox")).toBeNull()
  noActions()
})

test("a budget that is not an amount is not sent", async () => {
  const { user, server } = renderApp("#/requests/r1", {
    [GET]: json(details()),
    [ANSWER]: fail(422, "invalid", "refused"),
  })
  await loaded()
  for (const bad of ["1.000", "1,000.5", "-1", "abc", "1.", ".5", "9".repeat(400)]) {
    await user.clear(budgetBox())
    await user.click(budgetBox())
    await user.paste(bad)
    await user.click(button("Gửi câu trả lời"))
    expect(screen.getByRole("alert").textContent).toContain("ví dụ 5, 2.5 hoặc 2,50")
    expect(budgetBox().value).toBe(bad)
  }
  expect(server.count(ANSWER)).toBe(0)
  await user.clear(budgetBox())
  await user.type(budgetBox(), "  ")
  await user.click(button("Gửi câu trả lời"))
  expect(server.calls.find((c) => c.method === "POST")!.body).toEqual({ text: "" })
})

test("a refusal and a lost answer show why and keep the input", async () => {
  const { user, server } = renderApp("#/requests/r1", {
    [GET]: json(details()),
    [ANSWER]: [fail(422, "invalid", "write an answer"), "offline"],
  })
  await loaded()
  await user.type(budgetBox(), "0")
  await user.click(button("Gửi câu trả lời"))
  expect((await screen.findByRole("alert")).textContent).toBe("Chưa gửi được câu trả lờiwrite an answer")
  expect(budgetBox().value).toBe("0")
  await user.type(answerBox(), "text")
  await user.click(button("Gửi câu trả lời"))
  await waitFor(() => expect(screen.getByRole("alert").textContent).toContain("Không nhận được câu trả lời"))
  expect(answerBox().value).toBe("text")
  expect(server.count(ANSWER)).toBe(2)
})

test("approving sends the note and leaves a typed answer visible", async () => {
  const { user, server } = renderApp("#/requests/r1", {
    [GET]: json(details({ cause: "approve_spec" })),
    [APPROVE]: DECIDED,
  })
  await loaded()
  await user.type(answerBox(), "not sent")
  await user.type(box(/khi duyệt/), "fine")
  await user.click(button("Duyệt đặc tả"))
  expect((await screen.findByRole("status")).textContent).toContain("Đã duyệt đặc tả.")
  expect(server.calls.find((c) => c.method === "POST")!.body).toEqual({ note: "fine" })
  expect(answerBox().value).toBe("not sent")
  expect(answerBox().readOnly).toBe(true)
  expect(screen.queryByRole("textbox", { name: /khi duyệt/ })).toBeNull()
  noActions()
})

test("dismissing asks first; cancelling sends nothing", async () => {
  const { user, server } = renderApp("#/requests/r1", {
    [GET]: json(details()),
    [DISMISS]: json({ request: "r1", role: null, job: null }),
  })
  await loaded()
  await user.type(box(/khi bỏ qua/), "by hand")
  await user.click(button("Bỏ qua yêu cầu"))
  expect(screen.getByRole("dialog").textContent).toContain("quyết định cuối cùng")
  await user.click(button("Hủy"))
  expect(screen.queryByRole("dialog")).toBeNull()
  expect(server.count(DISMISS)).toBe(0)
  await user.click(button("Bỏ qua yêu cầu"))
  await user.click(button("Xác nhận bỏ qua"))
  expect((await screen.findByRole("status")).textContent).toBe("Đã bỏ qua yêu cầu.")
  expect(server.calls.find((c) => c.method === "POST")!.body).toEqual({ note: "by hand" })
  expect(server.count(DISMISS)).toBe(1)
})

test("already closed: how it was closed, no actions, the text stays", async () => {
  const { user } = renderApp("#/requests/r1", {
    // the server still says open, as a read that started earlier would
    [GET]: json(details()),
    [ANSWER]: fail(409, "already_closed", "r1 is already closed", CLOSED),
  })
  await loaded()
  await user.type(answerBox(), "too late")
  await user.type(budgetBox(), "3")
  await user.click(button("Gửi câu trả lời"))
  const section = await screen.findByRole("region", { name: "Yêu cầu đã đóng" })
  for (const part of ["Đã bỏ qua", "solved by hand", "cli"]) expect(section.textContent).toContain(part)
  expect(answerBox().value).toBe("too late")
  expect(budgetBox().value).toBe("3")
  noActions()
})

test("polling keeps typed text, finds the request closed and then stops", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true })
  const { user, server } = renderApp("#/requests/r1", {
    [GET]: [json(details()), json(details()), json(details(CLOSED as Partial<HumanRequest>))],
  })
  await loaded()
  await user.type(answerBox(), "keep me")
  await act(() => vi.advanceTimersByTimeAsync(10_000))
  expect(server.count(GET)).toBe(2)
  expect(answerBox().value).toBe("keep me")
  await act(() => vi.advanceTimersByTimeAsync(10_000))
  expect((await screen.findByRole("region", { name: "Yêu cầu đã đóng" })).textContent).toContain("solved by hand")
  expect(answerBox().value).toBe("keep me")
  expect(answerBox().readOnly).toBe(true)
  noActions()
  await act(() => vi.advanceTimersByTimeAsync(30_000))
  expect(server.count(GET)).toBe(3)
})

test("drafts and a send under way belong to the request, by its full id", async () => {
  const reply = held()
  const { user, server } = renderApp("#/requests/r", {
    "GET /api/requests/r": json(details()),
    [GET]: json(details()),
    "GET /api/requests/r2": json(details({ id: "r2" })),
    [ANSWER]: reply.reply,
  })
  await loaded()
  await user.type(answerBox(), "mine")
  await go("#/requests/r2")
  await loaded()
  expect(answerBox().value).toBe("")
  await go("#/requests/r1")
  await loaded()
  expect(answerBox().value).toBe("mine")
  await user.click(button("Gửi câu trả lời"))
  await go("#/requests/r2")
  await go("#/requests/r1")
  await loaded()
  expect(button("Gửi câu trả lời").disabled).toBe(true)
  await act(async () => reply.release(DECIDED))
  expect((await screen.findByRole("status")).textContent).toContain("job-7")
  expect(server.count(ANSWER)).toBe(1)
})

test("after an expired session and a new login the text is there and nothing is sent again", async () => {
  const { user, server } = renderApp("#/requests/r1", {
    [GET]: json(details()),
    [ANSWER]: fail(401, "unauthorized", "log in"),
  })
  await loaded()
  await user.type(answerBox(), "still here")
  await user.click(button("Gửi câu trả lời"))
  const password = await screen.findByLabelText(/mật khẩu/i)
  expect(screen.queryByText("why it stopped")).toBeNull()
  await user.type(password, "pw{Enter}")
  await loaded()
  expect(answerBox().value).toBe("still here")
  expect(server.count(ANSWER)).toBe(1)
})

test.each([
  ["answered", "Đã trả lời"],
  ["approved", "Đã duyệt"],
  ["dismissed", "Đã bỏ qua"],
] as const)("opening an %s request shows how it was closed and no actions", async (state, label) => {
  const closed = { state, answer: "the note", closed_by: "cli", closed_at: "2026-12-02T10:00:00Z" }
  renderApp("#/requests/r1", { [GET]: json(details({ ...closed, cause: "approve_spec" })) })
  const section = await screen.findByRole("region", { name: "Yêu cầu đã đóng" })
  for (const part of [label, "the note", "cli", "2/12/26"]) expect(section.textContent).toContain(part)
  expect(screen.queryByRole("textbox")).toBeNull()
  noActions()
})

test("a failed background refresh keeps the request and the typed text", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true })
  const { user } = renderApp("#/requests/r1", { [GET]: [json(details()), "offline"] })
  await loaded()
  await user.type(answerBox(), "keep me")
  await act(() => vi.advanceTimersByTimeAsync(10_000))
  expect((await screen.findByRole("alert")).textContent).toContain("nội dung có thể đã cũ")
  expect(screen.getByText("why it stopped")).toBeTruthy()
  expect(answerBox().value).toBe("keep me")
})

test("a session that expires while polling, then a login that finds the request closed", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true })
  const { user, server } = renderApp("#/requests/r1", {
    [GET]: [json(details()), fail(401, "unauthorized", "log in"), json(details(CLOSED as Partial<HumanRequest>))],
  })
  await loaded()
  await user.type(answerBox(), "copy me")
  await act(() => vi.advanceTimersByTimeAsync(10_000))
  const password = await screen.findByLabelText(/mật khẩu/i)
  expect(screen.queryByText("why it stopped")).toBeNull()
  await user.type(password, "pw{Enter}")
  await screen.findByRole("region", { name: "Yêu cầu đã đóng" })
  expect(answerBox().value).toBe("copy me")
  expect(answerBox().readOnly).toBe(true)
  noActions()
  expect(server.calls.filter((c) => c.method === "POST" && c.body && "text" in (c.body as object))).toEqual([])
})

test("after a decision the inbox is read again", async () => {
  const open = details().request
  const { user, server } = renderApp("#/", {
    "GET /api/requests": [json([open]), json([])],
    "GET /api/projects": json([]),
    [GET]: json(details()),
    [ANSWER]: DECIDED,
  })
  await screen.findByText("why it stopped")
  await go("#/requests/r1")
  await loaded()
  await user.type(answerBox(), "go on")
  await user.click(button("Gửi câu trả lời"))
  await screen.findByRole("status")
  await go("#/")
  await waitFor(() => expect(screen.queryByText("why it stopped")).toBeNull())
  expect(server.count("GET /api/requests")).toBe(2)
})
