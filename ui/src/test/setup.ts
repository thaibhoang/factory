import { cleanup } from "@testing-library/react"
import { afterEach } from "vitest"

afterEach(cleanup) // vitest has no globals here, so Testing Library cannot register it itself
