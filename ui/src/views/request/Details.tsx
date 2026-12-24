// What the server knows about a request. All of its text is the agents': shown as plain text.
import { useId, type ReactNode } from "react"
import { PlainText } from "@/components/PlainText"
import type { Handoff, RequestDetails } from "@/lib/api"
import { dateTime, usd } from "@/lib/format"
import { causeLabel } from "@/lib/labels"

const HANDOFF_LABELS: Record<string, string> = {
  subject: "Đối tượng",
  from: "Từ vai trò",
  to: "Đến vai trò",
  status: "Trạng thái",
  did: "Đã làm",
  refs: "Tham chiếu",
  changed: "Đã thay đổi",
  verify: "Kiểm chứng",
  findings: "Phát hiện",
  closed: "Đã đóng",
  resolves: "Đã xử lý",
  open: "Câu hỏi còn mở",
  next: "Việc tiếp theo",
  tasks: "Công việc",
  id: "Mã",
  created: "Thời điểm",
}

export function Section({ title, children }: { title: string; children: ReactNode }) {
  const id = useId()
  return (
    <section aria-labelledby={id} className="flex min-w-0 flex-col gap-2">
      <h2 id={id} className="font-semibold">
        {title}
      </h2>
      {children}
    </section>
  )
}

/** Terms and their values, one below the other. */
export function Terms({ items }: { items: [string, ReactNode][] }) {
  return (
    <dl className="flex min-w-0 flex-col gap-1 text-sm">
      {items.map(([term, value]) => (
        <div key={term} className="min-w-0">
          <dt className="text-muted-foreground">{term}</dt>
          <dd className="min-w-0">{value}</dd>
        </div>
      ))}
    </dl>
  )
}

function Texts({ texts }: { texts: unknown[] }) {
  return (
    <ul className="list-disc pl-5">
      {texts.map((text, i) => (
        <li key={i}>
          <Value value={text} />
        </li>
      ))}
    </ul>
  )
}

function Value({ value }: { value: unknown }) {
  return <PlainText>{typeof value === "string" ? value : JSON.stringify(value, null, 2)}</PlainText>
}

/** Every field the handoff has, so that none is left out. */
function HandoffTerms({ handoff }: { handoff: Handoff }) {
  return (
    <Terms
      items={Object.entries(handoff).map(([key, value]) => [
        Object.hasOwn(HANDOFF_LABELS, key) ? HANDOFF_LABELS[key]! : key,
        Array.isArray(value) ? <Texts texts={value} /> : <Value value={value} />,
      ])}
    />
  )
}

export function Details({ details }: { details: RequestDetails }) {
  const { request, resumes, feature_request, handoff, findings, answers, cost_usd } = details
  const questions = Array.isArray(request.data.questions) ? request.data.questions : []
  return (
    <>
      <Terms
        items={[
          ["Loại", causeLabel(request.cause)],
          ["Dự án", <Value value={request.project} />],
          ["Đối tượng", <Value value={request.subject} />],
          ["Bước đã dừng", request.role ?? "Không có"],
          ["Bước sẽ tiếp tục", resumes ?? "Không có"],
          ["Tạo lúc", dateTime(request.created_at)],
          ["Chi phí của tính năng", usd(cost_usd)],
        ]}
      />
      <Section title="Lý do">
        <PlainText>{request.reason}</PlainText>
      </Section>
      {questions.length > 0 && (
        <Section title="Câu hỏi">
          <Texts texts={questions} />
        </Section>
      )}
      <Section title="Yêu cầu tính năng">
        <PlainText>{feature_request ?? "Không có"}</PlainText>
      </Section>
      <Section title="Bàn giao gần nhất">
        {handoff ? <HandoffTerms handoff={handoff} /> : <p>Không có</p>}
      </Section>
      <Section title="Phát hiện còn mở">
        {findings.length === 0 ? (
          <p>Không có</p>
        ) : (
          <ul className="flex flex-col gap-2">
            {findings.map((finding) => (
              <li key={finding.id} className="min-w-0 rounded-lg border bg-card p-3">
                <PlainText className="text-sm text-muted-foreground">
                  {[finding.id, finding.sev, finding.ref, finding.at].filter(Boolean).join(" · ")} · số vòng:{" "}
                  {finding.rounds}
                </PlainText>
                <PlainText>{finding.msg}</PlainText>
              </li>
            ))}
          </ul>
        )}
      </Section>
      <Section title="Câu trả lời trước">
        {answers.length === 0 ? (
          <p>Không có</p>
        ) : (
          <ul className="flex flex-col gap-2">
            {answers.map((answer, i) => (
              <li key={i} className="min-w-0 rounded-lg border bg-card p-3">
                <PlainText className="text-sm text-muted-foreground">{answer.subject}</PlainText>
                {answer.questions.length > 0 && <Texts texts={answer.questions} />}
                <PlainText>{answer.answer}</PlainText>
              </li>
            ))}
          </ul>
        )}
      </Section>
    </>
  )
}
