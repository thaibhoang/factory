import { Badge } from "@/components/ui/badge"
import type { Feature } from "@/lib/api"
import { causeLabel, featureStateLabel } from "@/lib/labels"
import { href } from "@/lib/route"

/** The state of a feature in words and the stages behind it. */
export function FeatureStatus({ state, stages }: Pick<Feature, "state" | "stages">) {
  return (
    <div className="flex min-w-0 flex-col items-start gap-1">
      <Badge variant="outline">{featureStateLabel(state)}</Badge>
      {stages.length > 0 && (
        <ul aria-label="Giai đoạn" className="flex min-w-0 flex-col gap-1 text-sm">
          {stages.map((stage, i) => (
            <li key={i} className="wrap-anywhere">
              {stage.subject} · {stage.role ?? "không có vai trò"}
              {stage.request && (
                <>
                  {" · "}
                  <a className="underline" href={href({ view: "request", id: stage.request })}>
                    {causeLabel(stage.cause ?? "")}
                  </a>
                </>
              )}
            </li>
          ))}
        </ul>
      )}
    </div>
  )
}
