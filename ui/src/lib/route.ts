// Each view has its own address in the fragment (`#/…`).
import { useMemo, useSyncExternalStore } from "react"

export type Route =
  | { view: "inbox"; project?: string }
  | { view: "request"; id: string }
  | { view: "features"; project?: string }
  | { view: "feature"; project: string; id: string }
  | { view: "new" }
  | { view: "unknown" }

// as a path part these would name another address of the API
const isDots = (part: string) => part === "." || part === ".."

export function parse(hash: string): Route {
  const address = hash.replace(/^#/, "")
  const unknown: Route = { view: "unknown" }
  if (address === "" || address === "/") return { view: "inbox" }
  if (address === "/new") return { view: "new" }
  try {
    const list = /^\/(inbox|features)(?:\?project=([^&]*))?$/.exec(address)
    if (list) {
      const view = list[1] as "inbox" | "features"
      const project = decodeURIComponent(list[2] ?? "")
      if (view === "features" && isDots(project)) return unknown
      return project ? { view, project } : { view }
    }
    const feature = /^\/features\/([^/?]+)\/([^/?]+)$/.exec(address)
    if (feature) {
      const project = decodeURIComponent(feature[1]!)
      const id = decodeURIComponent(feature[2]!)
      return isDots(project) || isDots(id) ? unknown : { view: "feature", project, id }
    }
    const request = /^\/requests\/([^/?]+)$/.exec(address)
    if (request) {
      const id = decodeURIComponent(request[1]!)
      return isDots(id) ? unknown : { view: "request", id }
    }
  } catch {
    // a malformed `%`
  }
  return unknown
}

export function href(route: Exclude<Route, { view: "unknown" }>): string {
  switch (route.view) {
    case "inbox":
      return route.project ? `#/inbox?project=${encodeURIComponent(route.project)}` : "#/inbox"
    case "request":
      return `#/requests/${encodeURIComponent(route.id)}`
    case "features":
      return route.project ? `#/features?project=${encodeURIComponent(route.project)}` : "#/features"
    case "feature":
      return `#/features/${encodeURIComponent(route.project)}/${encodeURIComponent(route.id)}`
    case "new":
      return "#/new"
  }
}

function subscribe(listener: () => void): () => void {
  window.addEventListener("hashchange", listener)
  return () => window.removeEventListener("hashchange", listener)
}

export function useRoute(): Route {
  const hash = useSyncExternalStore(subscribe, () => window.location.hash)
  return useMemo(() => parse(hash), [hash])
}
