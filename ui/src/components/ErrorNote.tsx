import { PlainText } from "@/components/PlainText"
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert"
import { toApiError } from "@/lib/api"

const NO_ANSWER = "Không nhận được câu trả lời từ máy chủ. Hãy kiểm tra `factory web` còn chạy không."

/** A failed call: what failed (`title`, Vietnamese), then what the server said. */
export function ErrorNote({ title, error }: { title: string; error: unknown }) {
  const failure = toApiError(error)
  return (
    <Alert variant="destructive">
      <AlertTitle className="line-clamp-none">{title}</AlertTitle>
      <AlertDescription>
        <PlainText>{failure.kind === "server" ? failure.message : NO_ANSWER}</PlainText>
      </AlertDescription>
    </Alert>
  )
}
