// The signed-in part: navigation, logout and the view of the address.
import { QueryClientProvider } from "@tanstack/react-query"
import { useRef, useState } from "react"
import { AddressContext } from "@/components/address"
import { ErrorBoundary } from "@/components/ErrorBoundary"
import { ErrorNote } from "@/components/ErrorNote"
import { createQueryClient } from "@/components/query"
import { useServices } from "@/components/services"
import { StateArea } from "@/components/StateArea"
import { Button } from "@/components/ui/button"
import type { ApiError } from "@/lib/api"
import { href, useRoute } from "@/lib/route"
import { NAVIGATION, View } from "@/views"

function Logout() {
  const { session } = useServices()
  const [sending, setSending] = useState(false)
  const [error, setError] = useState<ApiError | null>(null)

  async function logout() {
    setSending(true)
    setError(null)
    const failure = await session.logout()
    setSending(false)
    setError(failure)
  }

  return (
    <>
      <Button variant="outline" size="sm" className="ml-auto" disabled={sending} onClick={logout}>
        Đăng xuất
      </Button>
      {error && (
        <div className="w-full">
          <ErrorNote title="Chưa đăng xuất được" error={error} />
        </div>
      )}
    </>
  )
}

export function Shell() {
  const [client] = useState(createQueryClient)
  const route = useRoute()
  const address = useRef(window.location.hash)

  return (
    <QueryClientProvider client={client}>
      <AddressContext value={address}>
        <header className="border-b">
          <div className="mx-auto flex w-full max-w-3xl flex-wrap items-center gap-2 p-4">
            <nav aria-label="Điều hướng" className="flex flex-wrap gap-1">
              {NAVIGATION.map(({ view, label, href }) => (
                <Button key={view} asChild size="sm" variant={route.view === view ? "secondary" : "ghost"}>
                  <a href={href} aria-current={route.view === view ? "page" : undefined}>
                    {label}
                  </a>
                </Button>
              ))}
            </nav>
            <Logout />
          </div>
          <div className="mx-auto w-full max-w-3xl px-4 pb-4">
            <StateArea />
          </div>
        </header>
        <main className="mx-auto w-full max-w-3xl p-4">
          {/* a new key per request and feature: nothing a view holds is carried over to another one */}
          <ErrorBoundary key={route.view === "request" || route.view === "feature" ? href(route) : route.view}>
            <View route={route} />
          </ErrorBoundary>
        </main>
      </AddressContext>
    </QueryClientProvider>
  )
}
