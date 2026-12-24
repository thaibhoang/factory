// Both stores together, as a logged-in owner meets them (FEAT-003 AC6, AC7, AC8, AC18).
import { expect, test } from "vitest"
import { createServices } from "@/lib/services"
import { fail, fakeServer, json } from "@/test/server"

const OK = json({ expires_at: "2027-01-01T00:00:00Z" })
const SUBMIT = "POST /api/projects/p/features"
const ANSWER = "POST /api/requests/R1/answer"

async function loggedIn(routes: Parameters<typeof fakeServer>[0]) {
  const server = fakeServer({ "GET /api/session": OK, "POST /api/login": OK, ...routes })
  const services = createServices()
  await services.session.start()
  const { workspace, api } = services
  const submit = () => {
    const { project, text } = workspace.submission().draft
    return workspace.submit(project, text, (key, request) => api.submit(project, { key, request }))
  }
  const answer = () =>
    workspace.decide("R1", "answer", ["answer"], () => api.answer("R1", { text: workspace.decision("R1").draft.answer }))
  const sent = (route: string) => server.calls.filter((c) => `${c.method} ${c.path}` === route).map((c) => c.body)
  return { server, ...services, submit, answer, sent }
}

test("an expired session keeps text and key, and repeats nothing", async () => {
  const expired = fail(401, "no_session")
  const { server, session, workspace, submit, answer, sent } = await loggedIn({
    [SUBMIT]: [expired, json({ feature: "FEAT-001" }, 201)],
    [ANSWER]: expired,
  })
  workspace.editSubmission({ project: "p", text: "work" })
  workspace.editDecision("R1", { answer: "yes" })
  await submit()
  expect(session.snapshot()).toEqual({ status: "out", expired: true })
  await session.login("p")
  await answer()
  await session.login("p")
  expect(server.count(SUBMIT)).toBe(1)
  expect(server.count(ANSWER)).toBe(1)
  expect(workspace.submission().draft.text).toBe("work")
  expect(workspace.decision("R1").draft.answer).toBe("yes")
  await submit()
  expect(sent(SUBMIT)[1]).toEqual(sent(SUBMIT)[0])
})

test("a logout that does not happen keeps the submit key", async () => {
  const { session, workspace, submit, sent } = await loggedIn({
    [SUBMIT]: "offline",
    "POST /api/logout": "offline",
  })
  workspace.editSubmission({ project: "p", text: "work" })
  await submit()
  expect(await session.logout()).toMatchObject({ kind: "no_answer" })
  expect(session.snapshot()).toEqual({ status: "in", epoch: 1 })
  await submit()
  expect(sent(SUBMIT)[1]).toEqual(sent(SUBMIT)[0])
})
