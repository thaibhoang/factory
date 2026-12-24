import { useQuery } from "@tanstack/react-query"
import { ErrorNote } from "@/components/ErrorNote"
import { Page } from "@/components/Page"
import { POLL } from "@/components/query"
import { useServices } from "@/components/services"
import { causeLabel } from "@/lib/labels"
import { ReviewFiles } from "@/views/review/ReviewFiles"
import { Decision } from "./Decision"
import { Details } from "./Details"

/** One request: what is needed to decide it, and the decision. */
export function RequestView({ id }: { id: string }) {
  const { api } = useServices()
  const { data, error } = useQuery({
    queryKey: ["request", id],
    queryFn: () => api.request(id),
    // a closed request does not change any more
    refetchInterval: ({ state }) =>
      state.data && state.data.request.state !== "open" ? false : POLL.refetchInterval,
  })
  const title = data ? `${causeLabel(data.request.cause)}: ${data.request.subject}` : `Yêu cầu ${id}`

  return (
    <Page title={title}>
      {error && (
        <ErrorNote
          title={data ? "Chưa cập nhật được, nội dung có thể đã cũ" : "Không tải được yêu cầu"}
          error={error}
        />
      )}
      {!data && !error && <p role="status">Đang tải yêu cầu…</p>}
      {data && (
        <>
          <Details details={data} />
          {data.review && <ReviewFiles review={data.review} />}
          {/* by the id of the answer: the address may hold a shortened one */}
          <Decision key={data.request.id} request={data.request} />
        </>
      )}
    </Page>
  )
}
