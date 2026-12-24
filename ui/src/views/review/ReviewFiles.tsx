import { useId } from "react"
import { PlainText } from "@/components/PlainText"
import type { Review } from "@/lib/api"

/** Placeholder: T-003-05 adds the file texts. It uses no services and no query. */
export function ReviewFiles({ review }: { review: Review }) {
  const title = useId()
  return (
    <section aria-labelledby={title} className="flex min-w-0 flex-col gap-2">
      <h2 id={title} className="font-semibold">
        Tệp cần duyệt
      </h2>
      {review.error && <PlainText className="text-destructive">{review.error}</PlainText>}
      {review.files.map((file) => (
        <h3 key={file.path} className="text-sm font-medium wrap-anywhere">
          {file.path}
        </h3>
      ))}
    </section>
  )
}
