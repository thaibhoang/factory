"""`factory queue pause|resume|status|cancel|reap`."""

from __future__ import annotations

import json
from typing import Annotated

import typer

from factory.queue.sqlite import SqliteQueue

app = typer.Typer(help="Durable job queue: pause switch, status, cancel.", no_args_is_help=True)


def _queue() -> SqliteQueue:
    from factory.config import load_for_cli
    from factory.queue import make_task_heads, section
    from factory.store import Store
    from factory.store.queue import QueueRepo
    from factory.system import SubprocessProc, SystemClock

    cfg = load_for_cli()
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    qc = section(cfg)
    q = SqliteQueue(QueueRepo(Store.open(cfg.db_path).db), SystemClock(), qc)
    q.task_heads = make_task_heads(
        cfg, SubprocessProc(), qc.worktrees_dir or cfg.state_dir / "wt"
    )  # as the worker
    return q


@app.command()
def pause() -> None:
    """Global kill switch: no new leases; workers finish their current jobs, then wait."""
    _queue().pause()
    typer.echo("queue paused")


@app.command()
def resume() -> None:
    """Allow leases again (waiting workers go on by themselves); also ends the wait for an outage."""
    _queue().resume()
    typer.echo("queue resumed")


@app.command()
def status() -> None:
    """Pause flag, job counts by state, leased jobs per project and kind (JSON)."""
    typer.echo(json.dumps(_queue().status(), indent=2, sort_keys=True))


@app.command()
def cancel(job_id: Annotated[str, typer.Argument()]) -> None:
    """Cancel a queued or leased job."""
    ok = _queue().cancel(job_id)
    typer.echo(f"{job_id}: {'cancelled' if ok else 'not queued/leased'}")
    if not ok:
        raise typer.Exit(1)


@app.command()
def reap() -> None:
    """Re-queue jobs whose lease expired (workers also do this on every lease)."""
    typer.echo(json.dumps({"reaped": _queue().reap()}))


@app.command("mark-merged")
def mark_merged(
    project: Annotated[str, typer.Argument()],
    task: Annotated[str, typer.Argument(help="Task id, e.g. T-012-03.")],
    sha: Annotated[str, typer.Option(help="Merge commit (after a manual merge).")] = "manual",
) -> None:
    """Record a task as merged by hand (after `merge.failed`): releases the held pm join / next batch."""
    from factory.models import TASK_RE, feature_of

    if not TASK_RE.match(task):
        typer.echo(f"not a task id: {task!r}", err=True)
        raise typer.Exit(2)
    q = _queue()
    feature = feature_of(task)
    assert feature is not None and q.task_heads is not None
    try:  # the record covers the task branch as it is now (later work reopens the task)
        head = q.task_heads(project, feature, {task}).get(task)
    except Exception as e:
        typer.echo(f"warning: cannot read the head of ctx/{task}: {e}", err=True)
        head = None
    q.repo.record_merge(project, feature, task, sha, q.clock.now(), task_head=head)
    if head is None:
        typer.echo(
            f"warning: ctx/{task} is missing or its worktree has uncommitted work: this record does not"
            " count as merged (commit or discard the work, then run mark-merged again)",
            err=True,
        )
        raise typer.Exit(1)
    from factory.store.human import HumanRepo

    human = HumanRepo(q.repo.db)
    for r in human.requests(project=project):
        if r.subject == task and r.cause == "merge":
            human.close(r.id, "dismissed", answer="merged by hand", by="mark-merged", now=q.clock.now())
    typer.echo(f"{task} recorded as merged into {feature}")
