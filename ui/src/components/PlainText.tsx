import type { ComponentProps } from "react"
import { cn } from "@/lib/utils"

/** Text that is not ours, as it is: line breaks stay, long words break. */
export function PlainText({ className, ...props }: ComponentProps<"div">) {
  return <div className={cn("min-w-0 whitespace-pre-wrap wrap-anywhere", className)} {...props} />
}
