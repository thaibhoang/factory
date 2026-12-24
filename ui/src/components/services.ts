import { createContext, useContext, useSyncExternalStore } from "react"
import type { Services } from "@/lib/services"

export const ServicesContext = createContext<Services | null>(null)

export function useServices(): Services {
  const services = useContext(ServicesContext)
  if (!services) throw new Error("no services: render inside App")
  return services
}

/** The owner's decision drafts and submit form; renders again when they change. */
export function useWorkspace<T>(select: (workspace: Services["workspace"]) => T): T {
  const { workspace } = useServices()
  return useSyncExternalStore(workspace.subscribe, () => select(workspace))
}
