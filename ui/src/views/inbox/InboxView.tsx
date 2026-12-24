import { useQuery } from "@tanstack/react-query"
import { ErrorNote } from "@/components/ErrorNote"
import { Page } from "@/components/Page"
import { PlainText } from "@/components/PlainText"
import { POLL } from "@/components/query"
import { useServices } from "@/components/services"
import { Label } from "@/components/ui/label"
import { NativeSelect, NativeSelectOption } from "@/components/ui/native-select"
import type { HumanRequest } from "@/lib/api"
import { age, dateTime, featureOf, useNow } from "@/lib/format"
import { causeLabel } from "@/lib/labels"
import { href } from "@/lib/route"

function ProjectFilter({ project }: { project?: string }) {
  const { api } = useServices()
  const { data = [], error } = useQuery({ queryKey: ["projects"], queryFn: () => api.projects() })
  // a project of the address that the server does not list stays visible
  const projects = project && !data.includes(project) ? [...data, project] : data

  return (
    <div className="flex min-w-0 flex-col items-start gap-2">
      <Label htmlFor="inbox-project">Dự án</Label>
      <NativeSelect
        id="inbox-project"
        className="max-w-full"
        value={project ?? ""}
        onChange={(e) => (window.location.hash = href({ view: "inbox", project: e.target.value || undefined }))}
      >
        <NativeSelectOption value="">Tất cả dự án</NativeSelectOption>
        {projects.map((name) => (
          <NativeSelectOption key={name} value={name}>
            {name}
          </NativeSelectOption>
        ))}
      </NativeSelect>
      {error && <ErrorNote title="Không tải được danh sách dự án" error={error} />}
    </div>
  )
}

function Entry({ request, now }: { request: HumanRequest; now: number }) {
  const feature = featureOf(request.subject)
  return (
    <li className="flex min-w-0 flex-col gap-1 rounded-lg border bg-card p-4">
      <a className="font-medium underline wrap-anywhere" href={href({ view: "request", id: request.id })}>
        {causeLabel(request.cause)}: {request.subject}
      </a>
      <p className="text-sm text-muted-foreground wrap-anywhere">
        Dự án {request.project}
        {feature && feature !== request.subject && ` · Tính năng ${feature}`}
        {" · "}
        <time dateTime={request.created_at} title={dateTime(request.created_at)}>
          {age(request.created_at, now)}
        </time>
      </p>
      <PlainText className="text-sm">{request.reason}</PlainText>
    </li>
  )
}

function Requests({ project }: { project?: string }) {
  const { api } = useServices()
  // no placeholder data: the list of another project must not show
  const { data, error } = useQuery({
    queryKey: ["inbox", project ?? null],
    queryFn: () => api.inbox(project),
    ...POLL,
  })
  const now = useNow(10_000)

  if (!data) {
    return error ? <ErrorNote title="Không tải được hộp thư" error={error} /> : <p role="status">Đang tải hộp thư…</p>
  }
  return (
    <>
      {error && <ErrorNote title="Chưa cập nhật được, danh sách có thể đã cũ" error={error} />}
      {data.length === 0 ? (
        <p>Không có yêu cầu nào đang chờ.</p>
      ) : (
        // the server's order: oldest first
        <ul className="flex flex-col gap-3">
          {data.map((request) => (
            <Entry key={request.id} request={request} now={now} />
          ))}
        </ul>
      )}
    </>
  )
}

export function InboxView({ project }: { project?: string }) {
  return (
    <Page title={project ? `Hộp thư: ${project}` : "Hộp thư"}>
      <ProjectFilter project={project} />
      <Requests project={project} />
    </Page>
  )
}
