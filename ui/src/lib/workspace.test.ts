import { expect, test, vi } from "vitest"
import type { Decided, Submitted } from "@/lib/api"
import { createServices } from "@/lib/services"
import { fail, fakeServer, held, json, type Reply } from "@/test/server"

const DECIDED: Decided = { request: "R1", role: "dev", job: "J1" }
const ANSWER = "POST /api/requests/R1/answer"
const SUBMIT = "POST /api/projects/p/features"
const CREATED = json({ feature: "FEAT-001" }, 201)

function setup(routes: Parameters<typeof fakeServer>[0]) {
  const server = fakeServer(routes)
  const { workspace, api } = createServices()
  const answer = () =>
    workspace.decide("R1", "answer", ["answer", "budget"], () => api.answer("R1", { text: "yes" }))
  const submit = (text: string) =>
    workspace.submit("p", text, (key, request) => api.submit("p", { key, request }))
  const keys = () => server.calls.map((c) => (c.body as { key: string }).key)
  return { server, workspace, api, answer, submit, keys }
}

test("sends once, ignores edits meanwhile and clears only what was sent", async () => {
  const reply = held()
  const { server, workspace, answer } = setup({ [ANSWER]: reply.reply })
  workspace.editDecision("R1", { answer: "yes", approveNote: "note" })
  const listener = vi.fn()
  workspace.subscribe(listener)
  const first = answer()
  const second = answer()
  expect(workspace.decision("R1").send).toEqual({ state: "sending", action: "answer" })
  workspace.editDecision("R1", { answer: "changed" })
  expect(workspace.decision("R1")).toBe(workspace.decision("R1"))
  expect(listener).toHaveBeenCalledTimes(1)
  reply.release(json(DECIDED))
  await Promise.all([first, second])
  await answer()
  expect(server.count(ANSWER)).toBe(1)
  expect(workspace.decision("R1")).toEqual({
    draft: { answer: "", budget: "", approveNote: "note", dismissNote: "" },
    send: { state: "done", action: "answer", result: DECIDED },
  })
  expect(workspace.decision("R2").draft.answer).toBe("")
})

test("a failure keeps the draft; after `already_closed` nothing more is sent", async () => {
  const { server, workspace, answer } = setup({
    [ANSWER]: [fail(422, "invalid"), fail(401, "no_session"), fail(409, "already_closed")],
  })
  workspace.editDecision("R1", { answer: "yes" })
  for (const code of ["invalid", "no_session", "already_closed"]) {
    await answer()
    expect(workspace.decision("R1").send).toMatchObject({ state: "failed", error: { code } })
  }
  await answer()
  expect(server.count(ANSWER)).toBe(3)
  expect(workspace.decision("R1").draft.answer).toBe("yes")
})

test("a send that ends after a reset is dropped", async () => {
  const decision = held()
  const submission = held()
  const { workspace, answer, submit } = setup({ [ANSWER]: decision.reply, [SUBMIT]: submission.reply })
  const sends = [answer(), submit("text")]
  workspace.reset()
  decision.release(json(DECIDED))
  submission.release("offline")
  await Promise.all(sends)
  expect(workspace.decision("R1").send).toEqual({ state: "idle" })
  expect(workspace.submission()).toEqual({ draft: { project: "", text: "" }, send: { state: "idle" }, attempts: [] })
})

test("submits once, with the trimmed text; success empties the form", async () => {
  const reply = held()
  const { server, workspace, submit, keys } = setup({ [SUBMIT]: [reply.reply, CREATED] })
  workspace.editSubmission({ project: "p", text: " text " })
  const first = submit(" text ")
  const second = submit(" text ")
  workspace.editSubmission({ text: "changed" })
  expect(workspace.submission().draft.text).toBe(" text ")
  reply.release(CREATED)
  await Promise.all([first, second])
  await submit("   ")
  expect(server.count(SUBMIT)).toBe(1)
  expect(server.calls[0]?.body).toEqual({ key: expect.stringMatching(/^[0-9a-f]{32}$/), request: "text" })
  const result: Submitted = { feature: "FEAT-001" }
  expect(workspace.submission()).toEqual({
    draft: { project: "", text: "" },
    send: { state: "done", action: "submit", result: { ...result, project: "p" } },
    attempts: [],
  })
  await submit("text")
  expect(keys()[1]).not.toBe(keys()[0])
})

test.each<[string, Reply]>([
  ["no answer", "offline"],
  ["5xx", fail(500, "internal")],
])("after %s: the same key for the same text, a warning for another", async (_, unclear) => {
  const { workspace, submit, keys } = setup({ [SUBMIT]: [unclear, unclear, fail(422, "invalid"), CREATED] })
  expect(workspace.duplicateRisk("p", "one")).toBe(false)
  await submit("one")
  expect(workspace.duplicateRisk("p", " one ")).toBe(false)
  expect(workspace.duplicateRisk("p", "two")).toBe(true)
  expect(workspace.duplicateRisk("q", "one")).toBe(true)
  await submit("two")
  expect(workspace.duplicateRisk("p", "one")).toBe(false)
  expect(workspace.duplicateRisk("p", "three")).toBe(true)
  await submit("one\n") // back to the first, refused clearly: it stays unclear
  expect(workspace.duplicateRisk("p", "one")).toBe(false)
  expect(workspace.submission().attempts.map((a) => a.unclear)).toEqual([true, true])
  expect(keys()[2]).toBe(keys()[0])
  expect(keys()[1]).not.toBe(keys()[0])
  await submit("two")
  expect(keys()[3]).toBe(keys()[1])
  expect(workspace.duplicateRisk("p", "anything")).toBe(false)
})

test("a clear refusal keeps the key and gives no warning", async () => {
  const { workspace, submit, keys } = setup({ [SUBMIT]: fail(401, "no_session") })
  await submit("one")
  expect(workspace.duplicateRisk("p", "two")).toBe(false)
  await submit("one")
  expect(keys()[1]).toBe(keys()[0])
})
