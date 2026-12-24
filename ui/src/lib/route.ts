// Each view has its own address in the fragment (`#/…`).
import { useMemo, useSyncExternalStore } from "react"

export type Route =
  | { view: "inbox"; project?: string }
  | { view: "request"; id: string }
  | { view: "new" }
  | { view: "unknown" }

export function parse(hash: string): Route {
  const address = hash.replace(/^#/, "")
  const unknown: Route = { view: "unknown" }
  if (address === "" || address === "/") return { view: "inbox" }
  if (address === "/new") return { view: "new" }
  try {
    const inbox = /^\/inbox(?:\?project=([^&]*))?$/.exec(address)
    if (inbox) {
      const project = decodeURIComponent(inbox[1] ?? "")
      return project ? { view: "inbox", project } : { view: "inbox" }
    }
    const request = /^\/requests\/([^/?]+)$/.exec(address)
    if (request) {
      const id = decodeURIComponent(request[1]!)
      // as a path part these would name another address of the API
      return id === "." || id === ".." ? unknown : { view: "request", id }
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
