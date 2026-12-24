import { QueryClient } from "@tanstack/react-query"

/** For queries that are read again while they are shown; the library pauses it while the page is hidden. */
export const POLL = { refetchInterval: 10_000 }

/** One per login: loaded data goes away with it. */
export function createQueryClient(): QueryClient {
  return new QueryClient({
    // "always": the default holds calls back while the browser is offline, also those to 127.0.0.1
    defaultOptions: { queries: { retry: false, networkMode: "always", staleTime: 0 } },
  })
}
