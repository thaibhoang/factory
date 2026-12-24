import { Component, type ReactNode } from "react"
import { Alert, AlertTitle } from "@/components/ui/alert"

type Props = { children: ReactNode; fallback?: ReactNode }

/** Shows `fallback` in place of children that fail to render. A new `key` tries again. */
export class ErrorBoundary extends Component<Props, { failed: boolean }> {
  state = { failed: false }

  static getDerivedStateFromError() {
    return { failed: true }
  }

  render() {
    if (!this.state.failed) return this.props.children
    return (
      this.props.fallback ?? (
        <Alert variant="destructive">
          <AlertTitle className="line-clamp-none">Không hiển thị được phần này.</AlertTitle>
        </Alert>
      )
    )
  }
}
