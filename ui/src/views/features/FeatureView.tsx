import { Page } from "@/components/Page"
import { href } from "@/lib/route"

/** The address of one feature; its content and timeline are T-004-02. */
export function FeatureView({ project, id }: { project: string; id: string }) {
  return (
    <Page title={id}>
      <a className="underline wrap-anywhere" href={href({ view: "features", project })}>
        Về danh sách tính năng của {project}
      </a>
    </Page>
  )
}
