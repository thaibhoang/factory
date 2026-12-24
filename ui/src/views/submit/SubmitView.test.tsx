import { act, screen, waitFor } from "@testing-library/react"
import { expect, test } from "vitest"
import { renderApp } from "@/test/render"
import { fail, held, json, type Answer, type Call } from "@/test/server"

const PROJECTS = "GET /api/projects"
const POST = "POST /api/projects/alpha/features"
const CREATED = json({ feature: "FEAT-007" })
const WARNING = /có thể đã được tạo/

const textBox = () => screen.getByRole<HTMLTextAreaElement>("textbox", { name: "Nội dung yêu cầu" })
const projectBox = () => screen.getByRole<HTMLSelectElement>("combobox", { name: "Dự án" })
const sendButton = () => screen.getByRole<HTMLButtonElement>("button", { name: "Gửi yêu cầu" })
const sent = (calls: Call[]) =>
  calls.filter((c) => c.method === "POST" && c.path.endsWith("/features")).map((c) => c.body as { key: string; request: string })
const go = (hash: string) =>
  act(async () => {
    window.location.hash = hash
    window.dispatchEvent(new HashChangeEvent("hashchange"))
  })

async function open(answers: Record<string, Answer | Answer[]> = {}, projects = ["alpha"]) {
  const app = renderApp("#/new", { [PROJECTS]: json(projects), [POST]: CREATED, ...answers })
  await screen.findByRole("option", { name: "alpha" })
  return app
}

test("a single project is preselected; success shows the id and empties the form until the next send", async () => {
  const second = held()
  const { server, services, user } = await open({ [POST]: [CREATED, second.reply] })
  expect(projectBox().value).toBe("alpha")
  expect(services.workspace.submission().draft.project).toBe("")

  await user.type(textBox(), "  add a thing ")
  await user.click(sendButton())
  await screen.findByRole("link", { name: "FEAT-007" })
  expect(textBox().value).toBe("")
  expect(sent(server.calls)[0]!.request).toBe("add a thing")

  await user.type(textBox(), "add a thing")
  expect(screen.getByRole("status").textContent).toBe("Đã tạo tính năng FEAT-007.")
  await user.click(sendButton())
  expect(screen.queryByRole("link", { name: "FEAT-007" })).toBeNull()
  expect(sent(server.calls)[1]!.key).not.toBe(sent(server.calls)[0]!.key)
})

test("an empty text or no project is not sent", async () => {
  const { server, user } = await open({}, ["alpha", "beta"])
  expect(projectBox().value).toBe("")
  await user.click(sendButton())
  expect(screen.getByText("Hãy chọn dự án.")).toBeTruthy()

  await user.selectOptions(projectBox(), "alpha")
  await user.type(textBox(), "   ")
  await user.click(sendButton())
  expect(screen.getByText("Hãy viết nội dung yêu cầu.")).toBeTruthy()
  expect(sent(server.calls)).toEqual([])
})

test("a double click sends once", async () => {
  const answer = held()
  const { server, user } = await open({ [POST]: answer.reply })
  await user.type(textBox(), "once")
  await user.dblClick(sendButton())
  expect(sendButton().disabled).toBe(true)
  await act(async () => answer.release(CREATED))
  await screen.findByRole("link", { name: "FEAT-007" })
  expect(server.count(POST)).toBe(1)
})

test.each([
  ["a lost answer", "offline" as const],
  ["a 5xx", fail(500, "internal", "boom")],
])("after %s: same key for the same text, a warning for a changed one", async (_, reply) => {
  const { server, user } = await open(
    { [POST]: [reply, reply, reply, CREATED], "POST /api/projects/beta/features": CREATED },
    ["alpha", "beta"],
  )
  await user.selectOptions(projectBox(), "alpha")
  await user.type(textBox(), "first")
  await user.click(sendButton())
  await screen.findByText("Chưa gửi được yêu cầu")
  expect(textBox().value).toBe("first")
  expect(screen.queryByText(WARNING)).toBeNull()

  await user.selectOptions(projectBox(), "beta")
  expect(screen.getByText(WARNING)).toBeTruthy()
  await user.selectOptions(projectBox(), "alpha")
  expect(screen.queryByText(WARNING)).toBeNull()

  await user.click(sendButton())
  await waitFor(() => expect(sendButton().disabled).toBe(false))
  await user.type(textBox(), " changed")
  expect(screen.getByText(WARNING)).toBeTruthy()
  await user.click(sendButton())
  await waitFor(() => expect(sendButton().disabled).toBe(false))

  await user.clear(textBox())
  await user.type(textBox(), "first")
  expect(screen.queryByText(WARNING)).toBeNull()
  await user.click(sendButton())
  await screen.findByRole("link", { name: "FEAT-007" })
  const [one, again, changed, back] = sent(server.calls).map((body) => body.key)
  expect(again).toBe(one)
  expect(changed).not.toBe(one)
  expect(back).toBe(one)
})

test("a clear refusal shows the message, keeps the text and warns of nothing", async () => {
  const { user } = await open({ [POST]: fail(422, "invalid", "too long") })
  await user.type(textBox(), "big")
  await user.click(sendButton())
  await screen.findByText("too long")
  await user.type(textBox(), "ger")
  expect(textBox().value).toBe("bigger")
  expect(screen.queryByText(WARNING)).toBeNull()
})

test("after a 401 and a new login the text and the key are still there", async () => {
  const { server, user } = await open({ [POST]: [fail(401, "unauthorized"), CREATED] })
  await user.type(textBox(), "kept")
  await user.click(sendButton())
  await user.type(await screen.findByLabelText("Mật khẩu"), "pw")
  await user.click(screen.getByRole("button", { name: "Đăng nhập" }))
  await screen.findByRole("option", { name: "alpha" })
  expect(textBox().value).toBe("kept")
  expect(server.count(POST)).toBe(1) // not sent again by itself

  await user.click(sendButton())
  await screen.findByRole("link", { name: "FEAT-007" })
  const [first, second] = sent(server.calls)
  expect(second!.key).toBe(first!.key)
})

test("a send under way is still shown after leaving and coming back", async () => {
  const answer = held()
  const { server, user } = await open({ [POST]: answer.reply, "GET /api/requests": json([]) })
  await user.type(textBox(), "slow")
  await user.click(sendButton())
  await go("#/inbox")
  await go("#/new")
  expect(screen.getByText("Đang gửi…")).toBeTruthy()
  expect(textBox().value).toBe("slow")
  expect(sendButton().disabled).toBe(true)

  await act(async () => answer.release(CREATED))
  await screen.findByRole("link", { name: "FEAT-007" })
  expect(textBox().value).toBe("")
  expect(server.count(POST)).toBe(1)
})

test("a failed project list says so with the server's message and nothing is sent", async () => {
  const { server, user } = renderApp("#/new", { [PROJECTS]: fail(422, "invalid", "bad config") })
  await screen.findByText("bad config", undefined, { timeout: 10_000 })
  expect(screen.getByText("Không tải được danh sách dự án")).toBeTruthy()
  await user.type(textBox(), "text")
  await user.click(sendButton())
  expect(screen.getByText("Hãy chọn dự án.")).toBeTruthy()
  expect(sent(server.calls)).toEqual([])
})

test("an unsent form is kept when the view is left", async () => {
  const { user } = await open({ "GET /api/requests": json([]) }, ["alpha", "beta"])
  await user.selectOptions(projectBox(), "beta")
  await user.type(textBox(), "draft")
  await go("#/inbox")
  await go("#/new")
  await screen.findByRole("option", { name: "beta" })
  expect(projectBox().value).toBe("beta")
  expect(textBox().value).toBe("draft")
})

test("a send that fails while the view is left is shown on return, and is not repeated", async () => {
  const answer = held()
  const { server, user } = await open({ [POST]: answer.reply, "GET /api/requests": json([]) })
  await user.type(textBox(), "slow")
  await user.click(sendButton())
  await go("#/inbox")
  await act(async () => answer.release("offline"))
  await go("#/new")
  await screen.findByText("Chưa gửi được yêu cầu")
  expect(textBox().value).toBe("slow")
  expect(sendButton().disabled).toBe(false)
  expect(server.count(POST)).toBe(1)
})

test("the new feature is linked in the project it was sent to, also later and after another choice", async () => {
  const { user } = await open({
    "GET /api/projects": json(["alpha", "beta"]),
    "POST /api/projects/alpha/features": CREATED,
    "GET /api/requests": json([]),
  })
  await screen.findByRole("option", { name: "alpha" })
  await user.selectOptions(projectBox(), "alpha")
  await user.type(textBox(), "thing")
  await user.click(sendButton())
  const link = await screen.findByRole("link", { name: "FEAT-007" })
  await user.selectOptions(projectBox(), "beta")
  expect(link.getAttribute("href")).toBe("#/features/alpha/FEAT-007")
  await go("#/inbox")
  await go("#/new")
  expect(screen.getByRole("link", { name: "FEAT-007" }).getAttribute("href")).toBe("#/features/alpha/FEAT-007")
})
