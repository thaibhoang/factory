import { memo, type ComponentProps } from "react"
import ReactMarkdown, { type Components, type ExtraProps } from "react-markdown"
import remarkGfm from "remark-gfm"
import { cn } from "@/lib/utils"

// The text is written by agents. Raw HTML stays text (no `rehype-raw`), and `a` and `img` below are the only
// places an address can reach the page.

/** The address as the browser would open it, if it may be followed. `http:foo` is relative to this server. */
function followable(address: string): string | null {
  if (!/^(https?:\/\/|mailto:)/i.test(address)) return null
  try {
    return new URL(address).href
  } catch {
    return null
  }
}

function Link({ href = "", children }: ComponentProps<"a">) {
  // footnote marks and their way back: there is nothing to show
  if (href.startsWith("#user-content-")) return <span>{children}</span>
  const url = followable(href)
  if (url === null) {
    return (
      <span>
        {children} ({href})
      </span>
    )
  }
  return (
    <span>
      <a href={url} target="_blank" rel="noopener noreferrer" className="underline underline-offset-4">
        {children}
      </a>{" "}
      <span className="text-muted-foreground">({url})</span>
    </span>
  )
}

function Image({ src, alt }: ComponentProps<"img">) {
  return (
    <span className="text-muted-foreground">
      [Hình: {alt || "không có mô tả"} — {typeof src === "string" ? src : ""}]
    </span>
  )
}

// The file sits under the page's h1, the section's h2 and its own h3.
function heading(Tag: "h4" | "h5" | "h6") {
  return function Heading({ children, className }: ComponentProps<"h1">) {
    // `sr-only` is the heading of the footnotes
    return <Tag className={cn("font-semibold", className === "sr-only" && "sr-only")}>{children}</Tag>
  }
}

/** The props for the DOM: without the syntax node that react-markdown adds. */
function dom<P extends ExtraProps>(props: P): Omit<P, "node"> {
  const rest = { ...props }
  delete rest.node
  return rest
}

const ALIGN: Record<string, string> = { left: "text-left", center: "text-center", right: "text-right" }
const alignment = (value: unknown) => (typeof value === "string" ? ALIGN[value] : undefined)

const components: Components = {
  a: ({ href, children }) => <Link href={href}>{children}</Link>,
  img: ({ src, alt }) => <Image src={src} alt={alt} />,
  h1: heading("h4"),
  h2: heading("h5"),
  h3: heading("h6"),
  h4: heading("h6"),
  h5: heading("h6"),
  h6: heading("h6"),
  ul: ({ children, className }) => (
    <ul className={cn("list-disc pl-6", className === "contains-task-list" && "list-none pl-2")}>{children}</ul>
  ),
  ol: ({ children, start }) => (
    <ol start={start} className="list-decimal pl-6">
      {children}
    </ol>
  ),
  input: ({ checked }) => (
    <span role="img" aria-label={checked ? "Đã xong" : "Chưa xong"}>
      {checked ? "☑" : "☐"}
    </span>
  ),
  blockquote: ({ children }) => <blockquote className="text-muted-foreground border-l-4 pl-3">{children}</blockquote>,
  code: ({ children }) => <code className="bg-muted rounded font-mono">{children}</code>,
  pre: ({ children }) => (
    <pre tabIndex={0} className="bg-muted overflow-x-auto rounded-md p-3 text-sm">
      {children}
    </pre>
  ),
  table: ({ children }) => (
    <div tabIndex={0} className="max-w-full overflow-x-auto">
      <table className="border-collapse text-sm">{children}</table>
    </div>
  ),
  th: ({ style, ...props }) => (
    <th {...dom(props)} className={cn("border px-2 py-1 text-left", alignment(style?.textAlign))} />
  ),
  td: ({ style, ...props }) => (
    <td {...dom(props)} className={cn("border px-2 py-1 align-top", alignment(style?.textAlign))} />
  ),
}

/** Memoized: the page is read again every 10 s, and the text seldom changes. */
export const Markdown = memo(function Markdown({ text }: { text: string }) {
  return (
    <div className="flex min-w-0 flex-col gap-3 wrap-break-word">
      <ReactMarkdown
        remarkPlugins={[remarkGfm]}
        // the default blanks unsafe addresses, and the owner must see them
        urlTransform={(url) => url}
        remarkRehypeOptions={{ footnoteLabel: "Chú thích", footnoteBackLabel: "Quay lại nội dung" }}
        components={components}
      >
        {text}
      </ReactMarkdown>
    </div>
  )
})
