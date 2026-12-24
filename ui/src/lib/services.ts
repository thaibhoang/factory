import {
  path,
  type Decided,
  type FactoryState,
  type Feature,
  type FeatureDetails,
  type HumanRequest,
  type Paused,
  type RequestDetails,
  type Submitted,
} from "@/lib/api"
import { SessionStore } from "@/lib/session"
import { Workspace } from "@/lib/workspace"

/** The stores and one function per endpoint the views use. */
export function createServices() {
  const workspace = new Workspace()
  const session = new SessionStore(workspace)
  const call = session.call
  const api = {
    projects: () => call<string[]>("GET", "/api/projects"),
    inbox: (project?: string) =>
      call<HumanRequest[]>("GET", project ? path`/api/requests?project=${project}` : "/api/requests"),
    request: (ref: string) => call<RequestDetails>("GET", path`/api/requests/${ref}`),
    answer: (ref: string, body: { text: string; add_budget?: number }) =>
      call<Decided>("POST", path`/api/requests/${ref}/answer`, body),
    approve: (ref: string, body: { note: string }) => call<Decided>("POST", path`/api/requests/${ref}/approve`, body),
    dismiss: (ref: string, body: { note: string }) => call<Decided>("POST", path`/api/requests/${ref}/dismiss`, body),
    submit: (project: string, body: { key: string; request: string }) =>
      call<Submitted>("POST", path`/api/projects/${project}/features`, body),
    features: (project: string) => call<Feature[]>("GET", path`/api/projects/${project}/features`),
    feature: (project: string, id: string) =>
      call<FeatureDetails>("GET", path`/api/projects/${project}/features/${id}`),
    state: () => call<FactoryState>("GET", "/api/state"),
    pause: () => call<Paused>("POST", "/api/pause"),
    resume: () => call<Paused>("POST", "/api/resume"),
  }
  return { session, workspace, api }
}

export type Services = ReturnType<typeof createServices>
