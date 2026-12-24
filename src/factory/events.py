"""Event kind constants (ARCHITECTURE §3). Blocks add their own constants in their packages."""

RUN_PLANNED = "run.planned"
RUN_DENIED = "run.denied"
RUN_STARTED = "run.started"
RUN_FINISHED = "run.finished"
RUN_KILLED = "run.killed"
RUN_RETRY = "run.retry"  # handoff fix-up retry
VERIFY_FINISHED = "verify.finished"
AFTER_AGENT_FAILED = "after_agent.failed"  # data: summaries, findings [{id, sev, ref, at, msg, source}]
HANDOFF_ACCEPTED = "handoff.accepted"  # data: handoff_id, status, to, findings [...], closed, resolves
HANDOFF_INVALID = "handoff.invalid"
ROUTE_DECIDED = "route.decided"
ESCALATED = "escalated"  # data: cause (orchestrator.ESCALATION_CAUSES), reason; opens a human request
# a spec waits for a human: data cause (store.human.SPEC_CAUSE), reason, handoff_id, questions, worktree;
# opens a human request. Not an escalation.
APPROVAL_REQUESTED = "approval.requested"
# pm said `done`: data cause (store.human.READY_CAUSE), reason, handoff_id, branch, worktree; opens a human
# request unless the feature already has an open or dismissed one. Not an escalation.
FEATURE_READY = "feature.ready"
TASK_DONE = "task.done"
FEATURE_DONE = "feature.done"  # every task done (and merged, with a merge queue): the pm join job starts
HOOK_ERROR = "hook.error"
JOB_ENQUEUED = "job.enqueued"
JOB_LEASED = "job.leased"
JOB_DONE = "job.done"
JOB_FAILED = "job.failed"
JOB_DEAD = "job.dead"  # data: error, attempts (out of attempts: reaped lease or failed retry)
FEATURE_SUBMITTED = "feature.submitted"  # data: by
HUMAN_ANSWERED = "human.answered"  # role: who resumes; data: request, cause, by, add_budget
HUMAN_APPROVED = "human.approved"  # role: who goes on; data: request, by
HUMAN_DISMISSED = "human.dismissed"  # data: request, cause, by
FACTORY_PAUSED = "factory.paused"  # an outage: no job starts before data.until; data: outage (kind), reason
BUDGET_EXCEEDED = "budget.exceeded"
LOOP_DETECTED = "loop.detected"
