import { Page } from "@/components/Page"

/** Placeholder: T-003-04. */
export function InboxView({ project }: { project?: string }) {
  return <Page title={project ? `Hộp thư: ${project}` : "Hộp thư"} />
}
