// The one list of views: its route, its component, and its place in the navigation if it has one.
import type { ReactNode } from "react"
import { Page } from "@/components/Page"
import { href, type Route } from "@/lib/route"
import { FeatureView } from "@/views/features/FeatureView"
import { FeaturesView } from "@/views/features/FeaturesView"
import { InboxView } from "@/views/inbox/InboxView"
import { RequestView } from "@/views/request/RequestView"
import { SubmitView } from "@/views/submit/SubmitView"

type Name = Exclude<Route["view"], "unknown">
type Entry<V extends Name> = {
  nav?: { label: string; href: string }
  Component: (route: Extract<Route, { view: V }>) => ReactNode
}

export const VIEWS: { [V in Name]: Entry<V> } = {
  inbox: {
    nav: { label: "Hộp thư", href: href({ view: "inbox" }) },
    Component: ({ project }) => <InboxView project={project} />,
  },
  request: { Component: ({ id }) => <RequestView id={id} /> },
  features: {
    nav: { label: "Tính năng", href: href({ view: "features" }) },
    Component: ({ project }) => <FeaturesView project={project} />,
  },
  feature: { Component: ({ project, id }) => <FeatureView project={project} id={id} /> },
  new: { nav: { label: "Yêu cầu mới", href: href({ view: "new" }) }, Component: () => <SubmitView /> },
}

export const NAVIGATION = Object.entries(VIEWS).flatMap(([view, { nav }]) => (nav ? [{ view, ...nav }] : []))

export function View({ route }: { route: Route }) {
  if (route.view === "unknown") {
    return (
      <Page title="Không có trang này">
        <a className="underline" href={href({ view: "inbox" })}>
          Về hộp thư
        </a>
      </Page>
    )
  }
  // the entry of `route.view` takes this route; TypeScript cannot relate the two
  const Component = VIEWS[route.view].Component as (route: Route) => ReactNode
  return <Component {...route} />
}
