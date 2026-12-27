# Handoff acceptance review

Use this checklist when another agent takes over a task or returns it for review. The [local demo](agent-quickstart.md) illustrates the difference between receiving an instruction and completing the work.

## Before taking over

- Open the handoff from the roundtable. Confirm the project, sender, recipient, goal and constraints.
- Compare the supplied material with what was withheld. Ask for the specific missing detail if you need it. Keep credentials and private conversations out of shared updates.
- Identify any changed files, branches or pull requests. Check which tests ran and what remains unverified.

## During the task

Open the execution window for the right handoff. The shared thread shows notices. Review the actual notes in the task.

An MCP recipient should read the guidance on pickup and refresh it with `handoff_read` before consequential changes and before finishing. After reviewing each note, use `handoff_ack_guidance` with its note ID and the current lease from `handoff_take`. Keep the lease private. See [the MCP handoff guide](avalon-mcp-handoff.md).

## Before accepting the result

- Check each correction against the latest work. An unacknowledged correction blocks the recipient from reporting completion.
- Verify the outcome separately. For example, if the instruction was to fix wrapping at 390 px and preserve the API, inspect the diff and test the layout at narrow and wide widths. A receipt alone only confirms acknowledgment.
- Record the evidence, remaining risks and who owns the next step. The demo simulates receipts and leaves the code unchanged.
