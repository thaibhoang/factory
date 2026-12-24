# factory UI

Vite, React, TypeScript, Tailwind and shadcn/ui. `factory web` serves the build (`dist/`, not committed).

```sh
npm ci          # once, and after package-lock.json changed
npm run check   # typecheck, lint, tests, build: the same four checks as in the gate
npm run dev     # http://127.0.0.1:5173, passes /api to `factory web` on port 8765
```

## Build and open

`npm ci && npm run build`, then `factory web` and open http://127.0.0.1:8765. The server serves `dist/` of this
checkout; a new build needs a reload, not a restart. Setup and password: `docs/OPERATIONS.md`, "Web UI and API".

## Check the content security policy (owner, before approving a merge)

The automated tests cover the header only; no test runs a real browser.

1. `npm ci && npm run build`, then `factory web`.
2. Open http://127.0.0.1:8765 with the browser console open, and log in.
3. Open every view, an `approve_spec` request whose files have tables and links, and the dismiss dialog.
4. Repeat at 360 px width, and in the system's light and dark mode.
5. Expected: no policy violation in the console, and no sideways scrolling of the page.

## Notes

- `src/components/ui/` and `src/lib/utils.ts` come from shadcn. `npx shadcn add` writes `import { cn } from "cn"`:
  change it to `@/lib/utils` and remove the package `cn`.
- Text from agents is not trusted: no raw HTML. No inline styles either: the content security policy blocks them.
- Packages, the lock file and the tool configuration are changed by the human only; the gate rejects it from agents.
