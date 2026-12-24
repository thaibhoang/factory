# factory UI

Vite, React, TypeScript, Tailwind and shadcn/ui. `factory web` serves the build (`dist/`, not committed).

```sh
npm ci          # once, and after package-lock.json changed
npm run check   # typecheck, lint, tests, build: the same four checks as in the gate
npm run dev     # http://127.0.0.1:5173, passes /api to `factory web` on port 8765
```

- `src/components/ui/` and `src/lib/utils.ts` come from shadcn. `npx shadcn add` writes `import { cn } from "cn"`:
  change it to `@/lib/utils` and remove the package `cn`.
- Text from agents is not trusted: no raw HTML. No inline styles either: the content security policy blocks them.
- Packages, the lock file and the tool configuration are changed by the human only; the gate rejects it from agents.
