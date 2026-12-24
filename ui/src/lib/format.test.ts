import { act, renderHook } from "@testing-library/react"
import { expect, test, vi } from "vitest"
import { age, dateTime, featureOf, usd, useNow, wait } from "@/lib/format"
import { causeLabel } from "@/lib/labels"

test("formats", () => {
  const start = "2026-12-24T10:00:00Z"
  const after = (ms: number) => age(start, Date.parse(start) + ms)
  expect([after(30_000), after(5 * 60_000), after(3 * 3_600_000), after(49 * 3_600_000)]).toEqual([
    "vừa xong",
    "5 phút trước",
    "3 giờ trước",
    "2 ngày trước",
  ])
  expect(dateTime(start)).toContain("26")
  expect(dateTime("?")).toBe("?")
  expect([wait(45), wait(120), wait(125)]).toEqual(["45 giây", "2 phút", "2 phút 5 giây"])
  expect(usd(1.5)).toContain("1,50")
  expect([featureOf("T-003-01"), featureOf("FEAT-012"), featureOf("x")]).toEqual(["FEAT-003", "FEAT-012", null])
})

test("names the causes; an unknown one stays as it is", () => {
  const causes = [
    ...["needs_human", "max_visits", "rounds", "denied", "overflow", "no_handoff", "after_agent", "submit", "merge"],
    ...["dead", "approve_spec", "feature_ready"],
  ]
  for (const cause of causes) expect(causeLabel(cause)).not.toBe(cause)
  expect(causeLabel("toString")).toBe("toString")
})

test("useNow is renewed", () => {
  vi.useFakeTimers({ now: 1000 })
  const { result } = renderHook(() => useNow())
  act(() => void vi.advanceTimersByTime(2000))
  expect(result.current).toBe(3000)
  vi.useRealTimers()
})
