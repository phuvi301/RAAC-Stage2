[Context summary request]
This conversation has grown too long. Stop the task for this one reply: do not call tools and do not produce your role's output. Write a summary that will replace the conversation after the task message; your last few turns stay verbatim after it, so the summary must carry everything you still need from the earlier part.

If an earlier `[Context summary]` message is present, update it: keep what is still true, correct what changed, add what happened since.

Use exactly these Markdown sections, in this order, and keep each one short:
## Goal and progress
What the task asks and how far you are.
## Files
Each file read or changed: its path, what you changed (or the facts from it you still rely on). Quote exact signatures, names and values you will reuse.
## Commands and tests
Each command or test run that still matters: the command, the result, and every still-failing test with its exact error message.
## Decisions
Choices made, assumptions taken and constraints learned, with the reason.
## Remaining work
The concrete next steps, in order.
## Open risks
Unverified claims, blockers and doubts.

Do not summarize or copy what you read from the global contract file or any other `context_files` entry: those files stay unchanged and readable. Under Files, list only which entries you rely on and their lines (e.g. `global_contract.json` DM-3 line 21, API-7 line 4) so you can read them again when needed.

Rules: keep exact paths, identifiers, error messages and numbers; never invent results or claim a check you did not run; drop content that is no longer relevant (superseded file versions, passing output already acted on). Answer with the summary only.
