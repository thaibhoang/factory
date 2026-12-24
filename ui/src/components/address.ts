import { createContext, type RefObject } from "react"

/** The address whose heading was last dealt with; at first the one the signed-in part was opened at. */
export const AddressContext = createContext<RefObject<string> | null>(null)
