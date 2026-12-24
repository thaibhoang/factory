// The runs and requests of a feature in one list. Their text is the agents': shown as plain text.
import { Fragment, type ReactNode } from "react"
import { PlainText } from "@/components/PlainText"
import type { HumanRequest, Run } from "@/lib/api"
import { dateTime, usd, wait } from "@/lib/format"
import { causeLabel, requestStateLabel } from "@/lib/labels"
import { href } from "@/lib/route"
import { Terms } from "@/views/request/Details"

const UNFINISHED = "Chưa kết thúc"
const NONE = "Không có"

function Value({ children }: { children: ReactNode }) {
  return <PlainText>{children}</PlainText>
}

function RunEntry({ run }: { run: Run }) {
  // a run without an end may be that of a killed worker: it is never said to be running
  const ended = run.end !== null
  return (
    <li className="flex min-w-0 flex-col gap-2 rounded-lg border bg-card p-4">
      <h3 className="font-medium">Lượt chạy</h3>
      <Terms
        items={[
          ["Đối tượng", <Value>{run.subject}</Value>],
          ["Vai trò", <Value>{run.role}</Value>],
          ["Mô hình", <Value>{run.model ?? NONE}</Value>],
          ["Bắt đầu", dateTime(run.start)],
          ["Thời lượng", run.end === null ? UNFINISHED : wait((Date.parse(run.end) - Date.parse(run.start)) / 1000)],
          ["Trạng thái lượt chạy", <Value>{ended ? run.status : UNFINISHED}</Value>],
          ["Trạng thái bàn giao", <Value>{run.handoff_status ?? NONE}</Value>],
          ["Chi phí", !ended ? UNFINISHED : run.cost_usd === null ? NONE : usd(run.cost_usd)],
        ]}
      />
    </li>
  )
}

function RequestEntry({ request }: { request: HumanRequest }) {
  const open = request.state === "open"
  const items: [string, ReactNode][] = [
    ["Đối tượng", <Value>{request.subject}</Value>],
    ["Loại", <Value>{causeLabel(request.cause)}</Value>],
    ["Trạng thái", requestStateLabel(request.state)],
    ["Mở lúc", dateTime(request.created_at)],
    ["Lý do", <Value>{request.reason}</Value>],
  ]
  if (!open) {
    if (request.answer) items.push(["Câu trả lời hoặc ghi chú", <Value>{request.answer}</Value>])
    items.push(
      ["Người quyết định", <Value>{request.closed_by ?? "Không rõ"}</Value>],
      ["Đóng lúc", request.closed_at ? dateTime(request.closed_at) : "Không rõ"],
    )
  }
  return (
    <li className="flex min-w-0 flex-col items-start gap-2 rounded-lg border-2 border-dashed bg-muted p-4">
      <h3 className="font-medium">Yêu cầu cần người quyết định</h3>
      <Terms items={items} />
      {open && (
        <a className="underline" href={href({ view: "request", id: request.id })}>
          Mở yêu cầu
        </a>
      )}
    </li>
  )
}

/** Oldest first: a run by its start, a request by when it was opened. */
export function Timeline({ runs, requests }: { runs: Run[]; requests: HumanRequest[] }) {
  const entries = [
    ...runs.map((run, i) => ({ at: run.start, key: `run-${i}`, node: <RunEntry run={run} /> })),
    ...requests.map((request) => ({
      at: request.created_at,
      key: `request-${request.id}`,
      node: <RequestEntry request={request} />,
    })),
  ].sort((a, b) => Date.parse(a.at) - Date.parse(b.at))

  if (entries.length === 0) return <p>Chưa có lượt chạy hay yêu cầu nào.</p>
  return (
    <ol aria-label="Dòng thời gian" className="flex min-w-0 flex-col gap-3">
      {entries.map(({ key, node }) => (
        <Fragment key={key}>{node}</Fragment>
      ))}
    </ol>
  )
}
