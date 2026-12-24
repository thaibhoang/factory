import { useContext, useEffect, useRef, useSyncExternalStore, type ReactNode } from "react"
import { AddressContext } from "@/components/address"

function subscribe(listener: () => void): () => void {
  window.addEventListener("hashchange", listener)
  return () => window.removeEventListener("hashchange", listener)
}

/**
 * The frame of a view: its one `h1`, focused after a change of address and never after a refresh.
 * A view renders it in every state (loading and failed too).
 */
export function Page({ title, children }: { title: string; children?: ReactNode }) {
  const address = useSyncExternalStore(subscribe, () => window.location.hash)
  const seenRef = useContext(AddressContext)
  const heading = useRef<HTMLHeadingElement>(null)

  useEffect(() => {
    if (!seenRef || seenRef.current === address) return
    seenRef.current = address
    // a select that changes the address (a filter) keeps the focus, or the keyboard would lose it at each choice
    if (!(document.activeElement instanceof HTMLSelectElement)) heading.current?.focus()
  }, [address, seenRef])

  return (
    <div className="flex min-w-0 flex-col gap-4">
      <h1 ref={heading} tabIndex={-1} className="text-xl font-semibold wrap-anywhere">
        {title}
      </h1>
      {children}
    </div>
  )
}
