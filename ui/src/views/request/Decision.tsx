// The decision on one request: the forms, how the send went and how the request was closed.
import { useQueryClient } from "@tanstack/react-query"
import { useId, useRef, useState, type ReactNode } from "react"
import { ErrorNote } from "@/components/ErrorNote"
import { PlainText } from "@/components/PlainText"
import { useServices, useWorkspace } from "@/components/services"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Textarea } from "@/components/ui/textarea"
import type { Closed, Decided, HumanRequest } from "@/lib/api"
import { dateTime } from "@/lib/format"
import type { DecisionDraft } from "@/lib/workspace"
import { Section, Terms } from "./Details"

type Action = "answer" | "approve" | "dismiss"

const FIELDS: Record<keyof DecisionDraft, string> = {
  answer: "Câu trả lời",
  budget: "Ngân sách thêm (USD, không bắt buộc)",
  approveNote: "Ghi chú khi duyệt (không bắt buộc)",
  dismissNote: "Ghi chú khi bỏ qua (không bắt buộc)",
}
const DONE: Record<string, string> = {
  answer: "Đã gửi câu trả lời.",
  approve: "Đã duyệt đặc tả.",
  dismiss: "Đã bỏ qua yêu cầu.",
}
const FAILED: Record<string, string> = {
  answer: "Chưa gửi được câu trả lời",
  approve: "Chưa duyệt được",
  dismiss: "Chưa bỏ qua được",
}
const STATES: Record<string, string> = { answered: "Đã trả lời", approved: "Đã duyệt", dismissed: "Đã bỏ qua" }
const BUDGET_FORMAT = "Chỉ nhập chữ số, tối đa hai chữ số thập phân, ví dụ 5, 2.5 hoặc 2,50."

/** `{}` for no extra budget, null for text that is not an amount. */
function parseBudget(text: string): { add_budget?: number } | null {
  const amount = text.trim()
  if (!amount) return {}
  if (!/^\d+([.,]\d{1,2})?$/.test(amount)) return null
  const value = Number(amount.replace(",", "."))
  // too many digits give Infinity, which JSON would send as null: "no budget"
  return Number.isFinite(value) ? { add_budget: value } : null
}

type FieldProps = {
  name: keyof DecisionDraft
  value: string
  readOnly: boolean
  onChange?: (value: string) => void
  error?: string
}

function Field({ name, value, readOnly, onChange, error }: FieldProps) {
  const id = useId()
  const props = {
    id,
    value,
    readOnly,
    onChange: (e: { target: { value: string } }) => onChange?.(e.target.value),
    "aria-invalid": error ? true : undefined,
    "aria-describedby": error ? `${id}-error` : undefined,
  }
  return (
    <div className="flex min-w-0 flex-col gap-2">
      <Label htmlFor={id}>{FIELDS[name]}</Label>
      {name === "budget" ? <Input inputMode="decimal" {...props} /> : <Textarea {...props} />}
      {error && (
        <p id={`${id}-error`} role="alert" className="text-sm text-destructive">
          {error}
        </p>
      )}
    </div>
  )
}

/** Dismissing is final, so it is asked for twice. */
function Dismiss({ disabled, onConfirm, children }: { disabled: boolean; onConfirm: () => void; children: ReactNode }) {
  const dialog = useRef<HTMLDialogElement>(null)
  const title = useId()
  return (
    <Section title="Bỏ qua">
      {children}
      <Button
        type="button"
        variant="destructive"
        className="self-start"
        disabled={disabled}
        onClick={() => dialog.current?.showModal()}
      >
        Bỏ qua yêu cầu
      </Button>
      <dialog
        ref={dialog}
        aria-labelledby={title}
        className="m-auto w-full max-w-sm rounded-lg border bg-card p-4 text-card-foreground backdrop:bg-black/50"
      >
        <div className="flex flex-col gap-3">
          <h3 id={title} className="font-semibold">
            Bỏ qua yêu cầu này?
          </h3>
          <p className="text-sm">Đây là quyết định cuối cùng, không thể hoàn tác. Sẽ không có bước nào chạy tiếp.</p>
          <div className="flex flex-wrap justify-end gap-2">
            <Button type="button" variant="outline" onClick={() => dialog.current?.close()}>
              Hủy
            </Button>
            <Button
              type="button"
              variant="destructive"
              onClick={() => {
                dialog.current?.close()
                onConfirm()
              }}
            >
              Xác nhận bỏ qua
            </Button>
          </div>
        </div>
      </dialog>
    </Section>
  )
}

function ClosedNote({ closed }: { closed: Closed }) {
  return (
    <Section title="Yêu cầu đã đóng">
      <Terms
        items={[
          ["Kết quả", STATES[closed.state] ?? closed.state],
          ["Câu trả lời hoặc ghi chú", <PlainText>{closed.answer || "Không có"}</PlainText>],
          ["Người quyết định", <PlainText>{closed.closed_by ?? "Không rõ"}</PlainText>],
          ["Lúc", closed.closed_at ? dateTime(closed.closed_at) : "Không rõ"],
        ]}
      />
    </Section>
  )
}

function Result({ action, result }: { action: string; result: Decided }) {
  return (
    <div role="status" className="flex min-w-0 flex-col gap-1">
      <p className="font-medium">{DONE[action]}</p>
      {result.role && <PlainText>Vai trò tiếp tục: {result.role}</PlainText>}
      {result.job && <PlainText>Công việc: {result.job}</PlainText>}
    </div>
  )
}

export function Decision({ request }: { request: HumanRequest }) {
  const { api, workspace } = useServices()
  const client = useQueryClient()
  const { id } = request
  const { draft, send } = useWorkspace((w) => w.decision(id))
  const [badBudget, setBadBudget] = useState(false)

  const refused =
    send.state === "failed" && send.error.kind === "server" && send.error.code === "already_closed"
      ? (send.error.data as Closed | null)
      : null
  // a read that started before the decision may still say open
  const closed = request.state !== "open" ? request : refused
  const over = closed !== null || send.state === "done"
  const sending = send.state === "sending"

  async function decide(action: Action, fields: (keyof DecisionDraft)[], call: () => Promise<Decided>) {
    await workspace.decide(id, action, fields, call)
    await Promise.all([
      client.invalidateQueries({ queryKey: ["inbox"] }),
      client.invalidateQueries({ queryKey: ["request"] }),
    ])
  }

  function answer() {
    const budget = parseBudget(draft.budget)
    setBadBudget(!budget)
    if (budget) void decide("answer", ["answer", "budget"], () => api.answer(id, { text: draft.answer, ...budget }))
  }

  const field = (name: keyof DecisionDraft, error?: string) => (
    <Field
      name={name}
      value={draft[name]}
      readOnly={sending || over}
      error={error}
      onChange={(value) => {
        if (name === "budget") setBadBudget(false)
        workspace.editDecision(id, { [name]: value })
      }}
    />
  )
  const unsent = (Object.keys(FIELDS) as (keyof DecisionDraft)[]).filter((name) => draft[name])

  return (
    <>
      {send.state === "done" && <Result action={send.action} result={send.result} />}
      {send.state === "failed" && <ErrorNote title={FAILED[send.action]!} error={send.error} />}
      {closed && <ClosedNote closed={closed} />}
      {over ? (
        unsent.length > 0 && (
          <Section title="Nội dung bạn đã nhập nhưng chưa gửi">
            {unsent.map((name) => (
              <div key={name}>{field(name)}</div>
            ))}
          </Section>
        )
      ) : (
        <>
          {sending && <p role="status">Đang gửi…</p>}
          <Section title="Trả lời">
            {field("answer")}
            {field("budget", badBudget ? BUDGET_FORMAT : undefined)}
            <Button type="button" className="self-start" disabled={sending} onClick={answer}>
              Gửi câu trả lời
            </Button>
          </Section>
          {request.cause === "approve_spec" && (
            <Section title="Duyệt">
              {field("approveNote")}
              <Button
                type="button"
                className="self-start"
                disabled={sending}
                onClick={() => void decide("approve", ["approveNote"], () => api.approve(id, { note: draft.approveNote }))}
              >
                Duyệt đặc tả
              </Button>
            </Section>
          )}
          <Dismiss
            disabled={sending}
            onConfirm={() =>
              void decide("dismiss", ["dismissNote"], () => api.dismiss(id, { note: draft.dismissNote }))
            }
          >
            {field("dismissNote")}
          </Dismiss>
        </>
      )}
    </>
  )
}
