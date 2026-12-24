import { useRef, useState, type FormEvent } from "react"
import { ErrorNote } from "@/components/ErrorNote"
import { useServices } from "@/components/services"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import type { ApiError } from "@/lib/api"
import { useNow, wait } from "@/lib/format"

type Failure = { error: ApiError; blockedUntil?: number }

function title(error: ApiError): string {
  if (error.status === 401) return "Sai mật khẩu"
  if (error.status === 429) return "Đăng nhập đang bị tạm khoá"
  return "Không đăng nhập được"
}

function Countdown({ until }: { until: number }) {
  const seconds = (until - useNow()) / 1000
  return <p className="text-sm">{seconds > 0 ? `Thử lại sau ${wait(seconds)}.` : "Bạn có thể thử lại."}</p>
}

export function LoginScreen({ expired }: { expired: boolean }) {
  const { session } = useServices()
  const [password, setPassword] = useState("")
  const [sending, setSending] = useState(false)
  const [failure, setFailure] = useState<Failure | null>(null)
  const busy = useRef(false) // set at once: a second submit may come before the next render

  async function login(event: FormEvent) {
    event.preventDefault()
    if (busy.current || !password) return
    busy.current = true
    setSending(true)
    setFailure(null)
    const error = await session.login(password)
    busy.current = false
    setSending(false)
    if (!error) return
    const retryAfter = error.kind === "server" && error.status === 429 ? error.retryAfter : undefined
    setFailure({ error, blockedUntil: retryAfter === undefined ? undefined : Date.now() + retryAfter * 1000 })
  }

  return (
    <main className="mx-auto flex w-full max-w-sm flex-col gap-4 p-4">
      <h1 className="text-xl font-semibold">Đăng nhập</h1>
      {expired && <p role="status">Phiên đăng nhập đã hết hạn.</p>}
      <form className="flex flex-col gap-3" onSubmit={login}>
        <Label htmlFor="password">Mật khẩu</Label>
        <Input
          id="password"
          type="password"
          autoComplete="current-password"
          autoFocus
          value={password}
          onChange={(e) => setPassword(e.target.value)}
        />
        <Button type="submit" disabled={sending}>
          {sending ? "Đang đăng nhập…" : "Đăng nhập"}
        </Button>
      </form>
      {failure && <ErrorNote title={title(failure.error)} error={failure.error} />}
      {failure?.blockedUntil !== undefined && <Countdown key={failure.blockedUntil} until={failure.blockedUntil} />}
    </main>
  )
}
