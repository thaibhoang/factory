-- queue block: the task branch head a verified merge covered (merged ⇔ it equals the task's current head)
ALTER TABLE queue_merges ADD COLUMN task_head TEXT;
