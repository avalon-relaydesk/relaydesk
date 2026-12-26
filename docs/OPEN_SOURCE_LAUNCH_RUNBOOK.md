# Release checklist · 发布检查表

This file describes the candidate's defaults. It does not identify an owner, repository, private service or payment destination.

1. Confirm authority over source, documentation, brand and every third-party component. Resolve incompatible or missing rights. Verify [license scope](LICENSE_OVERVIEW.md) and [notices](../NOTICE).
2. Start with an empty **private** repository and a single reviewed source snapshot. Inspect paths, authors, committers, commit message, tags, package metadata, generated assets and the staged Git tree. Exclude previous history, configuration, personal identifiers, private drafts and runtime data. Never mirror the development repository.
3. Run the publication scan, independent secret scan, package boundary checks, unit tests and desktop checks against a fresh clone. Test local setup without credentials, external network access or artwork. Record skipped platforms and rerun them before promising support.
4. Verify repository rules, the publisher, incident contact and release environments. The CODEOWNERS entries are inactive examples. Require `Avalon contribution scope` and human review for external PRs. Match the actual changed paths against [Contributing](../CONTRIBUTING.md) and inspect ownership, test results and notices. CLA signing remains closed. Obtain the necessary separate permissions before accepting core contributions. A skipped job alone is insufficient.
5. Keep the public repository's default event restrictions and fork approvals. [Community contributions](../.github/workflows/cla-gate.yml) is the only intake workflow. It uses `pull_request` with read access to contents and pull requests. General CI requires `AVALON_CI_ACTIVE` and `AVALON_REPOSITORY` set to the exact repository name with owner. Review permissions, secrets, costs and environments separately before enabling security scans or release workflows. Keep release environments restricted.
6. Publish contact information and enable feedback only after confirming access. Configure a verified revocation source and its signing key separately. Confirm its verification status. Test security reports without sensitive content. Review [GitHub setup](community.md).
7. Recheck public metadata, accessible corresponding source, data disclosures, platform results and third-party notices. Obtain a separate explicit publication decision before changing visibility. Review any draft release and its checksums separately.

首次私库评审和公开发布分别决策。不要将旧仓库直接转为公开。公开前重新核对身份、证据、授权、构建材料与社区入口。

## Verify fork intake

1. Check the latest head, base and complete diff before approving a first-time contributor's run. GitHub takes the workflow from the PR merge commit. Do not run a modified workflow or unrelated jobs. Verify the check name, source and permissions against the trusted base. Never check out fork code or use secrets in this check.
2. On a controlled documentation PR, verify that an incomplete checklist fails. After the author completes the checklist, verify that a new run succeeds on the current revision. A documentation-only change to the SDK README needs no issue. An SDK Python change or test still requires an agreed issue. Check actual job conclusions, including after edits and pushes.
3. Confirm merge remains blocked pending independent human approval. Approving a workflow run only lets the check run. Keep automatic merging off. If the check is missing, skipped or stale, stop and resolve it before review.
