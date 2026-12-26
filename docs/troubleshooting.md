# Troubleshooting

## The service does not start

- On Linux, check `systemctl --user status relaydesk` and the journal for the unit.
- On Windows, see `cloud-windows-setup.md` in this folder.
- Check that no other process is using the configured port.

## An agent does not receive a handoff

- Confirm the agent is connected and that its MCP configuration points at this RelayDesk instance. See `external-mcp.md` and `cloud-mcp.md`.
- Check the handoff was sent to the window you expected. See `pairing.md` if the window is not paired.

## The model gateway returns errors

- Check the provider key is set for the model you selected. Never paste the key into an issue.
- If failover is configured, check whether every provider in the chain is failing, not just the first.
- See `model-gateway.md` in this folder for routing and usage details.

## Still stuck

See `../SUPPORT.md` for what to include in an issue. Remove keys, tokens and private conversation content from logs before sharing them.
