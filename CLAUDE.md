# SubFlux project instructions

## Start of every session

Before anything else, even if the first message is about something unrelated:

1. Read `BUILD_PLAN.md`.
2. Run `git status` and `git log -5 --oneline`. Uncommitted changes mean the last session stopped without a handoff: compare them with the Handoff notes and work out where things stand.
3. Tell the author in two or three lines: current chunk, what was done, the next step. If the chunk is marked **Needs author**, say what is needed and wait.

## Rules

- `SPEC.md` describes what to build. `BUILD_PLAN.md` tracks progress and decisions. Both stay current.
- Work one chunk at a time, in the order in `BUILD_PLAN.md`.
- Check with `./scripts/check.sh` (runs everything in Docker, like CI). A chunk is done only when it passes, its `docs/` page is updated, `BUILD_PLAN.md` is updated, and it is committed (`Chunk N: <name>`).
- When the author says to stop (or asks for a handoff): write the exact next step in the chunk's Handoff notes, commit as `WIP: chunk N ...`, then confirm it is safe to clear.
- Record every decision the author makes in chat in the Decisions log, and confirm it was logged. Update `SPEC.md` too if behaviour changes.
- Git is local only. Never add a remote or push until the author says so (chunk 20).
- Ask before writing code if the spec is unclear or contradicts the samples (SPEC §18).
