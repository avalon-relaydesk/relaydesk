# Release checklist · 发布检查表

This file describes the candidate's defaults. It does not identify an owner, repository, private service or payment destination.

1. Confirm authority over source, documentation, brand and every third-party component. Resolve incompatible or missing rights. Verify [license scope](LICENSE_OVERVIEW.md) and [notices](../NOTICE).
2. Start with an empty **private** repository and a single reviewed source snapshot. Inspect paths, authors, committers, commit message, tags, package metadata, generated assets and the staged Git tree. Exclude previous history, configuration, personal identifiers, private drafts and runtime data. Never mirror the development repository.
3. Run the publication scan, independent secret scan, package boundary checks, unit tests and desktop checks against a fresh clone. Test local setup without credentials, external network access or artwork. Record skipped platforms and rerun them before promising support.
4. Configure a verified team, repository rules, release environments, incident contact and a private contributor records process. The CODEOWNERS entries are inactive examples. The draft contribution check blocks pull requests. Replace it only after approving the agreement and verifying review coverage. Require the applicable checks in repository rules. A skipped job alone is insufficient.
5. The repository variables `AVALON_REPOSITORY` and `AVALON_CI_ACTIVE` are required for CI. The repository value must match the full GitHub owner and repository. Activate `AVALON_INTAKE_ACTIVE`, `AVALON_SECURITY_ACTIVE` and `AVALON_RELEASE_ACTIVE` independently after reviewing permissions, secrets, costs and publication settings. Enable restricted release environments before release workflows. Keep all disabled for private review.
6. Publish contact information and enable feedback only after confirming access. Configure a verified revocation source and its signing key separately. Confirm its verification status. Test security reports without sensitive content. Review [GitHub setup](community.md).
7. Recheck public metadata, accessible corresponding source, data disclosures, platform results and third-party notices. Obtain a separate explicit publication decision before changing visibility. Review any draft release and its checksums separately.

首次私库评审和公开发布分别决策。不要将旧仓库直接转为公开。公开前重新核对身份、证据、授权、构建材料与社区入口。
