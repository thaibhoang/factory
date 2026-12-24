// The whole app at an address, against a fake server.
import { render } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { StrictMode } from "react"
import { App } from "@/App"
import { createServices } from "@/lib/services"
import { fakeServer, json } from "@/test/server"

export const SESSION = json({ expires_at: "2027-01-01T00:00:00Z" })

/** `address` is a fragment such as `#/new`. A session exists unless `answers` says otherwise. */
export function renderApp(address: string, answers: Parameters<typeof fakeServer>[0] = {}) {
  window.history.replaceState(null, "", address || window.location.pathname)
  const server = fakeServer({ "GET /api/session": SESSION, "POST /api/login": SESSION, ...answers })
  const services = createServices()
  const user = userEvent.setup()
  const view = render(
    <StrictMode>
      <App services={services} />
    </StrictMode>,
  )
  return { ...view, server, services, user }
}
