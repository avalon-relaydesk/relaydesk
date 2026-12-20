## Summary / 变更概述

<!-- Describe what this PR changes and why. Keep code PRs focused (<= 5 source files, <= 200 net source lines unless backed by an approved RFC). -->

## Linked Issue / 关联 Issue

<!-- Code PRs must link a maintainer-accepted (`status:accepted`) or RFC-approved (`rfc:approved`) issue that you have claimed via `/claim`. -->
Closes #

## AI Assistance Disclosure (Required) / AI 辅助披露（必填）

Select **one** and replace `[ ]` with `[x]`:
- [ ] `AI-None`: Written entirely by hand without AI coding assistants.
- [ ] `AI-Assisted`: Human-designed with AI assistance; I reviewed, understood, and tested every line.
- [ ] `AI-Generated`: Generated primarily by an AI coding agent; I audited every line and verified all behaviors locally.

Tool / Model used (if any):

## Human Verification & Testing Checklist (Required) / 人类实测核验（必填）

- [ ] I have personally read and understood **every single line** in this diff and take full responsibility for it.
- [ ] I ran `python3 -m desk.ops pr-check` (or `python3 -I probes/publication_check.py` + `unittest`) locally and all relevant tests pass.
- [ ] If modifying `web/`, I verified zero Strict-CSP violations (no inline `<script>`, `onclick=`, `style=`, or untrusted `innerHTML`) and ran `node --check`.
- [ ] I confirmed no personal tokens, real hostnames, private IPv4/IPv6 addresses, or local paths are included.
- [ ] I have checked ownership and third-party notices. Contributor agreements are drafts. No signatures, names or contact details belong in this PR.
