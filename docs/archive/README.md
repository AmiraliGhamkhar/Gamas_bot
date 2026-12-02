# Documentation archive

These files preserve historical audits, implementation evidence and superseded
operator guides. They are not instructions or authoritative descriptions of the
current code. Use the [current documentation index](../README.md) instead.

## Retained records

| Record | Why it remains |
| --- | --- |
| `AUDIT_*`, `AUDIT_architecture.md`, `AUDIT_notes.md`, `AUDIT_REPORT.md` | Prior repository, pipeline, Mini App, security and reliability findings, including evidence and residual-risk notes. Useful for understanding past decisions; not a current security assessment. |
| `PRODUCTION_READINESS.md`, `AUDIT_PHASE_8_ROLLOUT.md` | Historical verification snapshots with the exact test/deployment checks reported at the time. They do not establish current readiness. |
| `AUDIT_CAPACITY_PLAN.md` | Prior capacity measurements and proposals. Treat its estimates as historical, not current sizing advice. |
| `BOOKLET_COMPREHENSIVENESS_REPORT.md`, `PROMPT_1_OUTLINE_AUTHORITATIVE_REPORT.md`, `PROMPT_2_CONTENT_LOSS_REPORT.md` | Implementation rationale and regression evidence for the booklet pipeline. Current contracts are in [Booklet pipeline](../BOOKLET_PIPELINE.md). |
| `CHANGELOG_HISTORY.md` | Earlier detailed implementation history; current configuration and behavior are documented elsewhere. |

The reports contain historical findings that may have since been fixed, superseded
or invalidated. They are retained as project history, not as compliance evidence
or proof that a check still passes. No formal retention requirement was found in
the repository.

## Superseded deployment guides removed

The former `CPANEL.md`, `WINDOWS.md` and `DEPLOY_MINIAPP.md` guides duplicated
the maintained [Deployment](../DEPLOYMENT.md) and [Operations](../OPERATIONS.md)
instructions. Their current install, process-supervision and app-build steps were
checked against those guides before removal. The old variants had no independent
audit or compliance purpose.
