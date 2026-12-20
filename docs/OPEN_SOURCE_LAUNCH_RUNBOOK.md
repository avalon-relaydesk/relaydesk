# Release checklist · 发布检查表

This file describes the candidate's defaults. It does not identify an owner, repository, private service or payment destination.

1. Confirm authority over source, documentation, brand and every third-party component. Resolve incompatible or missing rights. Verify [license scope](LICENSE_OVERVIEW.md) and [notices](../NOTICE).
2. Start with an empty **private** repository and a single reviewed source snapshot. Inspect paths, authors, committers, commit message, tags, package metadata, generated assets and the staged Git tree. Exclude previous history, configuration, personal identifiers, private drafts and runtime data. Never mirror the development repository.
3. Run the publication scan, independent secret scan, package boundary checks, unit tests and desktop checks against a fresh clone. Test local setup without credentials, external network access or artwork. Record skipped platforms and rerun them before promising support.
4. Verify repository rules, the publisher, incident contact and release environments. The CODEOWNERS entries are inactive examples. Require `Avalon contribution scope` and human review for external PRs. Match the actual changed paths against [Contributing](../CONTRIBUTING.md) and inspect ownership, test results and notices. CLA signing remains closed. Obtain the necessary separate permissions before accepting core contributions. A skipped job alone is insufficient.
5. The read-only community scope check runs on pull requests without repository variables. Leave the separate legacy `AVALON_INTAKE_ACTIVE` switch off. It enforces a different claim and label process. General CI requires `AVALON_CI_ACTIVE` and `AVALON_REPOSITORY` set to the exact repository name with owner. Review permissions, secrets, costs and environments separately before enabling security scans or release workflows. Keep release environments restricted.
6. Publish contact information and enable feedback only after confirming access. Configure a verified revocation source and its signing key separately. Confirm its verification status. Test security reports without sensitive content. Review [GitHub setup](community.md).
7. Recheck public metadata, accessible corresponding source, data disclosures, platform results and third-party notices. Obtain a separate explicit publication decision before changing visibility. Review any draft release and its checksums separately.

首次私库评审和公开发布分别决策。不要将旧仓库直接转为公开。公开前重新核对身份、证据、授权、构建材料与社区入口。
