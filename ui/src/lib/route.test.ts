import { act, renderHook } from "@testing-library/react"
import { expect, test } from "vitest"
import { href, parse, useRoute, type Route } from "@/lib/route"

test.each<[string, Route]>([
  ["", { view: "inbox" }],
  ["#/", { view: "inbox" }],
  ["#/inbox", { view: "inbox" }],
  ["#/inbox?project=a%26b", { view: "inbox", project: "a&b" }],
  ["#/requests/R-1", { view: "request", id: "R-1" }],
  ["#/new", { view: "new" }],
  ["#/requests/", { view: "unknown" }],
  ["#/requests/%", { view: "unknown" }],
  ["#/requests/%2E%2E", { view: "unknown" }],
  ["#/inbox?project=%E0%A4%A", { view: "unknown" }],
  ["#/other", { view: "unknown" }],
])("parses %s", (hash, route) => {
  expect(parse(hash)).toEqual(route)
})

test("href is read back", () => {
  for (const route of [
    { view: "inbox" },
    { view: "inbox", project: "a b/c?" },
    { view: "request", id: "x/y#%" },
    { view: "new" },
  ] as const) {
    expect(parse(href(route))).toEqual(route)
  }
})

test("useRoute follows the address", async () => {
  window.location.hash = ""
  const { result } = renderHook(useRoute)
  expect(result.current).toEqual({ view: "inbox" })
  await act(async () => {
    window.location.hash = "#/new"
    await new Promise((resolve) => window.addEventListener("hashchange", resolve, { once: true }))
  })
  expect(result.current).toEqual({ view: "new" })
})
