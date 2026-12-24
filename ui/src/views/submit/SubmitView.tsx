import { useQuery } from "@tanstack/react-query"
import { useState, type FormEvent } from "react"
import { ErrorNote } from "@/components/ErrorNote"
import { Page } from "@/components/Page"
import { useServices, useWorkspace } from "@/components/services"
import { Alert, AlertDescription } from "@/components/ui/alert"
import { Button } from "@/components/ui/button"
import { Label } from "@/components/ui/label"
import { NativeSelect, NativeSelectOption } from "@/components/ui/native-select"
import { Textarea } from "@/components/ui/textarea"
import { href } from "@/lib/route"

const NO_PROJECT = "Hãy chọn dự án."
const NO_TEXT = "Hãy viết nội dung yêu cầu."
const DUPLICATE =
  "Yêu cầu gửi trước đó có thể đã được tạo. Gửi nội dung này bây giờ có thể tạo thêm một tính năng thứ hai."

function FieldError({ id, children }: { id: string; children: string }) {
  return (
    <p id={id} role="alert" className="text-sm text-destructive">
      {children}
    </p>
  )
}

function SubmitForm() {
  const { api, workspace } = useServices()
  const { draft, send } = useWorkspace((w) => w.submission())
  const { data: projects, error } = useQuery({ queryKey: ["projects"], queryFn: () => api.projects() })
  const [tried, setTried] = useState(false)
  // a single project is chosen without being written into the draft
  const project = draft.project || (projects?.length === 1 ? projects[0]! : "")
  // without a project (the list is still loading) there is nothing to compare with what was sent
  const risk = useWorkspace((w) => project !== "" && w.duplicateRisk(project, draft.text))
  const listed = projects ?? []
  const options = project && !listed.includes(project) ? [...listed, project] : listed
  const sending = send.state === "sending"
  const noProject = tried && !project
  const noText = tried && !draft.text.trim()

  function submit(event: FormEvent) {
    event.preventDefault()
    const missing = !project || !draft.text.trim()
    setTried(missing)
    if (missing) return
    void workspace.submit(project, draft.text, (key, request) => api.submit(project, { key, request }))
  }

  return (
    <>
      {send.state === "done" && (
        <p role="status" className="font-medium wrap-anywhere">
          Đã tạo tính năng{" "}
          <a className="underline" href={href({ view: "feature", project: send.result.project, id: send.result.feature })}>
            {send.result.feature}
          </a>
          .
        </p>
      )}
      {send.state === "failed" && <ErrorNote title="Chưa gửi được yêu cầu" error={send.error} />}
      {error && <ErrorNote title="Không tải được danh sách dự án" error={error} />}
      <form className="flex min-w-0 flex-col gap-4" onSubmit={submit}>
        <div className="flex min-w-0 flex-col items-start gap-2">
          <Label htmlFor="submit-project">Dự án</Label>
          <NativeSelect
            id="submit-project"
            className="max-w-full"
            value={project}
            disabled={sending}
            aria-invalid={noProject || undefined}
            aria-describedby={noProject ? "submit-project-error" : undefined}
            onChange={(e) => workspace.editSubmission({ project: e.target.value })}
          >
            <NativeSelectOption value="">Chọn dự án</NativeSelectOption>
            {options.map((name) => (
              <NativeSelectOption key={name} value={name}>
                {name}
              </NativeSelectOption>
            ))}
          </NativeSelect>
          {noProject && <FieldError id="submit-project-error">{NO_PROJECT}</FieldError>}
        </div>
        <div className="flex min-w-0 flex-col gap-2">
          <Label htmlFor="submit-text">Nội dung yêu cầu</Label>
          <Textarea
            id="submit-text"
            value={draft.text}
            readOnly={sending}
            aria-invalid={noText || undefined}
            aria-describedby={noText ? "submit-text-error" : undefined}
            onChange={(e) => workspace.editSubmission({ text: e.target.value })}
          />
          {noText && <FieldError id="submit-text-error">{NO_TEXT}</FieldError>}
        </div>
        {risk && (
          <Alert>
            <AlertDescription>{DUPLICATE}</AlertDescription>
          </Alert>
        )}
        {sending && <p role="status">Đang gửi…</p>}
        <Button type="submit" className="self-start" disabled={sending}>
          Gửi yêu cầu
        </Button>
      </form>
    </>
  )
}

export function SubmitView() {
  return (
    <Page title="Yêu cầu mới">
      <SubmitForm />
    </Page>
  )
}
