import { useQuery } from "@tanstack/react-query"
import { useEffect } from "react"
import { ErrorNote } from "@/components/ErrorNote"
import { Page } from "@/components/Page"
import { PlainText } from "@/components/PlainText"
import { POLL } from "@/components/query"
import { useServices } from "@/components/services"
import { Label } from "@/components/ui/label"
import { NativeSelect, NativeSelectOption } from "@/components/ui/native-select"
import type { Feature } from "@/lib/api"
import { usd } from "@/lib/format"
import { href } from "@/lib/route"
import { FeatureStatus } from "@/views/features/FeatureStatus"

const MAX_CHARS = 200
const MAX_LINES = 4

/** The start of a request text, marked when something is left out. */
function start(text: string): string {
  const lines = text.split("\n").slice(0, MAX_LINES).join("\n")
  // by code points: a cut must not split a character
  const cut = Array.from(lines).slice(0, MAX_CHARS).join("")
  return cut === text ? text : `${cut}… (đã cắt bớt)`
}

function ProjectChoice({ project }: { project?: string }) {
  const { api } = useServices()
  const { data, error } = useQuery({ queryKey: ["projects"], queryFn: () => api.projects() })
  const only = !project && data?.length === 1 ? data[0] : undefined
  // the chosen project is in the address; `replace`, so that Back does not return to the choice made here
  useEffect(() => {
    if (only) window.location.replace(href({ view: "features", project: only }))
  }, [only])
  const listed = data ?? []
  // a project of the address that the server does not list stays visible
  const projects = project && !listed.includes(project) ? [...listed, project] : listed

  return (
    <div className="flex min-w-0 flex-col items-start gap-2">
      <Label htmlFor="features-project">Dự án</Label>
      <NativeSelect
        id="features-project"
        className="max-w-full"
        value={project ?? ""}
        onChange={(e) => (window.location.hash = href({ view: "features", project: e.target.value || undefined }))}
      >
        <NativeSelectOption value="">Chọn dự án</NativeSelectOption>
        {projects.map((name) => (
          <NativeSelectOption key={name} value={name}>
            {name}
          </NativeSelectOption>
        ))}
      </NativeSelect>
      {error && <ErrorNote title="Không tải được danh sách dự án" error={error} />}
      {!project &&
        (data ? (
          <p>{data.length ? "Hãy chọn dự án để xem các tính năng." : "Chưa có dự án nào."}</p>
        ) : (
          !error && <p role="status">Đang tải danh sách dự án…</p>
        ))}
    </div>
  )
}

function Entry({ project, entry }: { project: string; entry: Feature }) {
  return (
    <li className="flex min-w-0 flex-col gap-2 rounded-lg border bg-card p-4">
      <a className="font-medium underline wrap-anywhere" href={href({ view: "feature", project, id: entry.feature })}>
        {entry.feature}
      </a>
      {entry.request ? (
        <PlainText className="text-sm">{start(entry.request)}</PlainText>
      ) : (
        <p className="text-sm text-muted-foreground">Không có nội dung yêu cầu.</p>
      )}
      <FeatureStatus state={entry.state} stages={entry.stages} />
      <p className="text-sm text-muted-foreground">Chi phí: {usd(entry.cost_usd)}</p>
    </li>
  )
}

function Features({ project }: { project: string }) {
  const { api } = useServices()
  // no placeholder data: the list of another project must not show
  const { data, error } = useQuery({
    queryKey: ["features", project],
    queryFn: () => api.features(project),
    ...POLL,
  })

  if (!data) {
    return error ? (
      <ErrorNote title="Không tải được danh sách tính năng" error={error} />
    ) : (
      <p role="status">Đang tải danh sách tính năng…</p>
    )
  }
  return (
    <>
      {error && <ErrorNote title="Chưa cập nhật được, danh sách có thể đã cũ" error={error} />}
      {data.length === 0 ? (
        <p>Dự án này chưa có tính năng nào.</p>
      ) : (
        // the server's order: newest first
        <ul aria-label="Tính năng" className="flex flex-col gap-3">
          {data.map((entry) => (
            <Entry key={entry.feature} project={project} entry={entry} />
          ))}
        </ul>
      )}
    </>
  )
}

export function FeaturesView({ project }: { project?: string }) {
  return (
    <Page title={project ? `Tính năng: ${project}` : "Tính năng"}>
      <ProjectChoice project={project} />
      {project && <Features project={project} />}
    </Page>
  )
}
