import { useId, useState } from "react"
import { ErrorBoundary } from "@/components/ErrorBoundary"
import { PlainText } from "@/components/PlainText"
import { Button } from "@/components/ui/button"
import type { Review, ReviewFile } from "@/lib/api"
import { Markdown } from "./Markdown"

/** A larger Markdown file opens as source: rendering it can stall the page. */
const MAX_RENDERED_BYTES = 200_000

// Why a file has no text (`review.py`).
const REASONS: Record<string, string> = {
  outside: "Tệp nằm ngoài thư mục làm việc",
  missing: "Không tìm thấy tệp",
  not_a_file: "Không phải là tệp đọc được",
  not_text: "Không phải tệp văn bản",
  too_large: "Tệp quá lớn",
}

function Source({ text }: { text: string }) {
  return <PlainText className="bg-muted rounded-md p-3 font-mono text-sm">{text}</PlainText>
}

function MarkdownFile({ text, heading }: { text: string; heading: string }) {
  const [source, setSource] = useState(() => new Blob([text]).size > MAX_RENDERED_BYTES)
  return (
    <>
      <Button
        type="button"
        variant="outline"
        size="sm"
        className="self-start"
        aria-describedby={heading}
        onClick={() => setSource(!source)}
      >
        {source ? "Xem bản định dạng" : "Xem mã nguồn"}
      </Button>
      {source ? (
        <Source text={text} />
      ) : (
        <ErrorBoundary
          key={text}
          fallback={
            <>
              <p className="text-destructive text-sm">Không định dạng được tệp này. Dưới đây là mã nguồn.</p>
              <Source text={text} />
            </>
          }
        >
          <Markdown text={text} />
        </ErrorBoundary>
      )}
    </>
  )
}

function FileView({ file: { path, text, reason } }: { file: ReviewFile }) {
  const heading = useId()
  let body
  if (text === null) {
    body = (
      <PlainText className="text-muted-foreground text-sm">
        {reason !== null && Object.hasOwn(REASONS, reason) ? REASONS[reason] : (reason ?? "Không có nội dung")}
      </PlainText>
    )
  } else if (/\.(md|markdown)$/i.test(path)) {
    body = <MarkdownFile text={text} heading={heading} />
  } else {
    body = <Source text={text} />
  }
  return (
    <div className="flex min-w-0 flex-col gap-2 border-t pt-2">
      <h3 id={heading} className="text-sm font-medium wrap-anywhere">
        {path}
      </h3>
      {body}
    </div>
  )
}

/** The files of an `approve_spec` request. Their text is not trusted. It uses no services and no query. */
export function ReviewFiles({ review }: { review: Review }) {
  const title = useId()
  return (
    <section aria-labelledby={title} className="flex min-w-0 flex-col gap-2">
      <h2 id={title} className="font-semibold">
        Tệp cần duyệt
      </h2>
      {review.error && <PlainText className="text-destructive">{review.error}</PlainText>}
      {review.files.map((file) => (
        <FileView key={file.path} file={file} />
      ))}
    </section>
  )
}
