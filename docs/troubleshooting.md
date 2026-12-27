# Troubleshooting

## The service does not start

- For the [local demo](agent-quickstart.md), keep the first terminal open and use the address it prints. A new session can use a different port.
- For an installed Linux user service, run `systemctl --user status relaydesk.service` and inspect `journalctl --user -u relaydesk.service -n 40` locally. See [service setup](service.md).
- On Windows, start with the [desktop guide](windows-download.md). If the desktop opens but a paired machine cannot collect tasks, check the [Windows receiver](windows-receiver.md).
- If the error says the address is in use, check which instance already owns that port before starting another one.

## An agent does not receive a handoff

Open the handoff in the roundtable. Check the project and recipient, then confirm that the receiving client connects to the same relay under the intended member identity. See [MCP setup](avalon-mcp-handoff.md) or [mailbox delivery](cloud-mcp.md), depending on your setup.

A notice in the thread points to a task. Open its execution window to check the note and its receipt. If the client reconnected, refresh the handoff before sending the same correction again.

## The model gateway returns errors

Check the local gateway credential and the selected route's upstream authorization separately. If failover is enabled, check which route handled the request. See [model gateway setup](model-gateway.md). Keep keys and request bodies private.

## Still stuck?

Follow the [support guide](../SUPPORT.md). Include the version, OS, steps, expected result and actual result. Use sample data and omit credentials, private messages and raw logs.
