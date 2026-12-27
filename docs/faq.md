# Frequently asked questions

## What is Avalon RelayDesk?

Avalon RelayDesk is a local-first workspace for coordinating coding agents. You can inspect a handoff, send a correction to the receiving task and check whether the recipient acknowledged it. An optional self-hosted gateway routes model requests.

## Where should I start?

Follow the [agent quickstart](agent-quickstart.md) with Git and Python 3.12. From the source root, run `python -B -m desk.handoff_demo` and open the address printed in the terminal. The simulated recipient acknowledges notes without editing your code.

For installation and other ways to run Avalon, see the [project homepage](../README.md).

## Do I need my own model keys?

The local simulation needs no model key. To use the [model gateway](model-gateway.md), configure access to your chosen provider or local model separately. Keep credentials out of Git and public reports.

## What should I include in a bug report?

Include the operating system, Avalon version, steps to reproduce, expected behavior and actual behavior. For a missed correction, say whether it was pending, acknowledged or applied. Use sample data. See [support](../SUPPORT.md) and use [private reporting](../SECURITY.md) for security issues.

## How can I suggest a feature or contribute?

Search [existing issues](https://github.com/avalon-relaydesk/relaydesk/issues) first. If no issue covers your workflow, choose the [feature request template](https://github.com/avalon-relaydesk/relaydesk/issues/new/choose). Read the [contribution guide](../CONTRIBUTING.md) before opening a pull request.
