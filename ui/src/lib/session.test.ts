import { expect, test } from "vitest"
import { createServices } from "@/lib/services"
import { fail, fakeServer, held, json, noContent, type Reply } from "@/test/server"

const OK = json({ expires_at: "2027-01-01T00:00:00Z" })
const NO_SESSION = fail(401, "no_session")

async function loggedIn(routes: Parameters<typeof fakeServer>[0] = {}) {
  const server = fakeServer({ "GET /api/session": OK, "POST /api/login": OK, ...routes })
  const services = createServices()
  await services.session.start()
  return { server, ...services }
}

test("start: in, out, or unreachable with a retry", async () => {
  const server = fakeServer({ "GET /api/session": ["offline", NO_SESSION] })
  const { session } = createServices()
  expect(session.snapshot()).toEqual({ status: "checking" })
  await session.start()
  expect(session.snapshot()).toMatchObject({ status: "unreachable", error: { kind: "no_answer" } })
  await Promise.all([session.start(), session.start()])
  expect(session.snapshot()).toEqual({ status: "out", expired: false })
  expect(server.count("GET /api/session")).toBe(2)
})

test("login: a refusal is returned, success starts a new epoch", async () => {
  const { session } = await loggedIn({ "POST /api/login": [fail(401, "wrong_password"), OK] })
  expect(session.snapshot()).toEqual({ status: "in", epoch: 1 })
  expect(await session.login("x")).toMatchObject({ code: "wrong_password" })
  expect(session.snapshot()).toEqual({ status: "in", epoch: 1 })
  expect(await session.login("y")).toBeNull()
  expect(session.snapshot()).toEqual({ status: "in", epoch: 2 })
})

test("a 401 ends the session, a late one of an old session does not", async () => {
  const late = held()
  const { session, api } = await loggedIn({
    "GET /api/projects": [late.reply, NO_SESSION],
  })
  let notified = 0
  session.subscribe(() => notified++)
  const old = api.projects().catch((e: unknown) => e)
  await expect(api.projects()).rejects.toMatchObject({ status: 401 })
  expect(session.snapshot()).toEqual({ status: "out", expired: true })
  await session.login("p")
  late.release(NO_SESSION)
  await old
  expect(session.snapshot()).toEqual({ status: "in", epoch: 2 })
  expect(notified).toBe(2)
})

test.each<[string, Reply]>([
  ["success", noContent],
  ["401", NO_SESSION],
])("logout (%s) discards what was typed", async (_, reply) => {
  const { session, workspace } = await loggedIn({ "POST /api/logout": reply })
  workspace.editSubmission({ text: "draft" })
  workspace.editDecision("R1", { answer: "a" })
  expect(await session.logout()).toBeNull()
  expect(session.snapshot()).toEqual({ status: "out", expired: false })
  expect(workspace.submission().draft.text).toBe("")
  expect(workspace.decision("R1").draft.answer).toBe("")
})

test("a failed logout changes nothing", async () => {
  const { session, workspace } = await loggedIn({ "POST /api/logout": fail(503, "busy") })
  workspace.editSubmission({ text: "draft" })
  expect(await session.logout()).toMatchObject({ code: "busy" })
  expect(session.snapshot()).toEqual({ status: "in", epoch: 1 })
  expect(workspace.submission().draft.text).toBe("draft")
})
