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
  ["#/features", { view: "features" }],
  ["#/features?project=a%26b", { view: "features", project: "a&b" }],
  ["#/features/alpha/FEAT-001", { view: "feature", project: "alpha", id: "FEAT-001" }],
  ["#/features?project=..", { view: "unknown" }],
  ["#/features/alpha", { view: "unknown" }],
  ["#/features/%2E%2E/FEAT-001", { view: "unknown" }],
  ["#/features/alpha/%2E", { view: "unknown" }],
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
    { view: "features" },
    { view: "features", project: "a b/c?" },
    { view: "feature", project: "a/b", id: "x?#%" },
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
