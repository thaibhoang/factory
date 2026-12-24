// The state of the factory, shown above every view, with pause and resume.
import { useQuery, useQueryClient } from "@tanstack/react-query"
import { useRef, useState } from "react"
import { ErrorNote } from "@/components/ErrorNote"
import { PlainText } from "@/components/PlainText"
import { POLL } from "@/components/query"
import { useServices } from "@/components/services"
import { Button } from "@/components/ui/button"
import { toApiError, type ApiError, type FactoryState } from "@/lib/api"
import { dateTime, usd } from "@/lib/format"

type Action = "pause" | "resume"
type Sent =
  | { state: "idle" }
  | { state: "sending"; action: Action }
  | { state: "done"; action: Action }
  | { state: "failed"; action: Action; error: ApiError }

const DONE: Record<Action, string> = { pause: "Đã tạm dừng.", resume: "Đã cho chạy tiếp." }
const FAILED: Record<Action, string> = { pause: "Chưa tạm dừng được", resume: "Chưa cho chạy tiếp được" }

function money({ spent_usd, limit_usd }: FactoryState["today"]): string {
  if (spent_usd === null && limit_usd === null) return "Không có dữ liệu chi phí"
  const spent = spent_usd === null ? "không có dữ liệu" : usd(spent_usd)
  const limit = limit_usd === null ? "không giới hạn" : usd(limit_usd)
  return `Chi hôm nay: ${spent} · Giới hạn ngày: ${limit}`
}

function Values({ state }: { state: FactoryState }) {
  const { paused, outage, jobs, running, today } = state
  return (
    <>
      <p className="font-medium">{paused ? "Nhà máy đang tạm dừng" : "Nhà máy không tạm dừng"}</p>
      {outage && (
        <div className="min-w-0">
          <p className="font-medium text-destructive">Đang có sự cố, sẽ thử lại lúc {dateTime(outage.until)}</p>
          <PlainText>{outage.reason}</PlainText>
        </div>
      )}
      <p>
        Việc đang chạy: {jobs.running} · Việc đang xếp hàng: {jobs.queued}
      </p>
      <p className="wrap-anywhere">{money(today)}</p>
      {running.length > 0 && (
        <details className="min-w-0">
          <summary className="cursor-pointer underline">Xem các việc đang chạy</summary>
          <ul aria-label="Việc đang chạy" className="flex min-w-0 flex-col gap-1 pt-1">
            {running.map((job) => (
              <li key={job.job} className="wrap-anywhere">
                {job.project} · {job.subject} · {job.role ?? "không có vai trò"}
              </li>
            ))}
          </ul>
        </details>
      )}
    </>
  )
}

function Controls({ state }: { state: FactoryState }) {
  const { api } = useServices()
  const client = useQueryClient()
  const [sent, setSent] = useState<Sent>({ state: "idle" })
  // set at once: a second click can arrive before the buttons are drawn as disabled
  const busy = useRef(false)

  async function press(action: Action) {
    if (busy.current) return
    busy.current = true
    setSent({ state: "sending", action })
    // a read that started before the action must not replace what is read after it
    await client.cancelQueries({ queryKey: ["state"] })
    try {
      await api[action]()
      setSent({ state: "done", action })
    } catch (e) {
      setSent({ state: "failed", action, error: toApiError(e) })
    }
    busy.current = false
    // also after a failure: the action may have been applied; this drops a read still under way
    void client.invalidateQueries({ queryKey: ["state"] })
  }

  const offer = (action: Action, label: string, effect: string) => (
    <div className="flex min-w-0 flex-wrap items-center gap-2">
      <Button
        type="button"
        size="sm"
        variant="outline"
        disabled={sent.state === "sending"}
        onClick={() => void press(action)}
      >
        {label}
      </Button>
      <p className="min-w-0 flex-1 basis-48 text-muted-foreground">{effect}</p>
    </div>
  )

  return (
    <>
      {!state.paused && offer("pause", "Tạm dừng", "Việc đang chạy sẽ làm xong, không việc mới nào bắt đầu.")}
      {(state.paused || state.outage) &&
        offer(
          "resume",
          "Chạy tiếp",
          state.outage
            ? "Cho việc mới bắt đầu lại, đồng thời kết thúc việc chờ do sự cố."
            : "Cho việc mới bắt đầu lại.",
        )}
      {sent.state === "sending" && <p role="status">Đang gửi…</p>}
      {sent.state === "done" && <p role="status">{DONE[sent.action]}</p>}
      {sent.state === "failed" && <ErrorNote title={FAILED[sent.action]} error={sent.error} />}
    </>
  )
}

export function StateArea() {
  const { api } = useServices()
  const { data, error } = useQuery({ queryKey: ["state"], queryFn: api.state, ...POLL })

  return (
    <section aria-label="Trạng thái nhà máy" className="flex min-w-0 flex-col gap-2 text-sm">
      {error && (
        <ErrorNote
          title={data ? "Chưa cập nhật được trạng thái, nội dung có thể đã cũ" : "Không rõ trạng thái nhà máy"}
          error={error}
        />
      )}
      {!data && !error && <p>Đang đọc trạng thái nhà máy…</p>}
      {data && (
        <>
          <Values state={data} />
          <Controls state={data} />
        </>
      )}
    </section>
  )
}
