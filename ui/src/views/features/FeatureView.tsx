import { useQuery } from "@tanstack/react-query"
import { ErrorNote } from "@/components/ErrorNote"
import { Page } from "@/components/Page"
import { PlainText } from "@/components/PlainText"
import { POLL } from "@/components/query"
import { useServices } from "@/components/services"
import { usd } from "@/lib/format"
import { href } from "@/lib/route"
import { FeatureStatus } from "@/views/features/FeatureStatus"
import { Timeline } from "@/views/features/Timeline"
import { Section, Terms } from "@/views/request/Details"

/** One feature: what was asked, where it stands and what happened. */
export function FeatureView({ project, id }: { project: string; id: string }) {
  const { api } = useServices()
  // no placeholder data: another feature must not show
  const { data, error } = useQuery({
    queryKey: ["feature", project, id],
    queryFn: () => api.feature(project, id),
    ...POLL,
  })

  return (
    <Page title={id}>
      <a className="underline wrap-anywhere" href={href({ view: "features", project })}>
        Về danh sách tính năng của {project}
      </a>
      {error && (
        <ErrorNote
          title={data ? "Chưa cập nhật được, nội dung có thể đã cũ" : "Không tải được tính năng"}
          error={error}
        />
      )}
      {!data && !error && <p role="status">Đang tải tính năng…</p>}
      {data && (
        <>
          <Terms
            items={[
              ["Dự án", <PlainText>{project}</PlainText>],
              ["Chi phí", usd(data.cost_usd)],
            ]}
          />
          <Section title="Trạng thái">
            <FeatureStatus state={data.state} stages={data.stages} />
          </Section>
          <Section title="Yêu cầu tính năng">
            <PlainText>{data.request || "Không có nội dung yêu cầu."}</PlainText>
          </Section>
          <Section title="Dòng thời gian">
            <Timeline runs={data.runs} requests={data.requests} />
          </Section>
        </>
      )}
    </Page>
  )
}
