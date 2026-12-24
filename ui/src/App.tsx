import { useEffect, useSyncExternalStore } from "react"
import { ErrorNote } from "@/components/ErrorNote"
import { LoginScreen } from "@/components/LoginScreen"
import { ServicesContext } from "@/components/services"
import { Shell } from "@/components/Shell"
import { Button } from "@/components/ui/button"
import type { Services } from "@/lib/services"

export function App({ services }: { services: Services }) {
  const { session } = services
  const state = useSyncExternalStore(session.subscribe, session.snapshot)

  useEffect(() => void session.start(), [session])

  return (
    <ServicesContext value={services}>
      {state.status === "in" ? (
        <Shell key={state.epoch} />
      ) : state.status === "out" ? (
        <LoginScreen expired={state.expired} />
      ) : (
        <main className="mx-auto flex w-full max-w-sm flex-col items-start gap-4 p-4">
          {state.status === "checking" ? (
            <p role="status">Đang kiểm tra phiên đăng nhập…</p>
          ) : (
            <>
              <ErrorNote title="Không kết nối được" error={state.error} />
              <Button onClick={() => void session.start()}>Thử lại</Button>
            </>
          )}
        </main>
      )}
    </ServicesContext>
  )
}
