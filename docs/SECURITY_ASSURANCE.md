# Phase 2 certification readiness — registration portal v0.2.5

**Decision: regression checks passed; certification pending.** The evidence covers registration and team documents at [2e2a966e7d](https://github.com/wccomps/reg-portal/tree/2e2a966e7d4727716151fdf68c8901992e280d47de625ade83493c11f08f397d), not the earlier PR or a verified deployment. Competition submissions, grading and external payment processing are not assessed. See the [threat model](THREAT_MODEL.md) for scope, flows F1–F7 and residual risks.

## Evidence

- [Release test job](https://github.com/wccomps/reg-portal/actions/runs/49867304329/job/153667829257): Django system checks clean, no migration drift, 227 tests run with one skipped and no failures. The [release workflow](https://github.com/wccomps/reg-portal/actions/runs/49867304329) also built the image and published the chart. Neither result identifies a running deployment.
- Local rerun on the same source revision: PostgreSQL 16, Django test database, debug mode. **134 passed, none skipped**, including concurrent registration. The runs overlap; do not add the counts or assume which test CI skipped. The Compose guide specifies PostgreSQL 18, not the version exercised locally.

## Control evidence

Each named regression passed in the focused run. It supports the stated scenario, not the whole category. The final column identifies the additional evidence needed for a release decision. R1–R5 refer to the [risk register](THREAT_MODEL.md#residual-risk-register); D1–D5 are deployment checks below.

| ID · STRIDE | Control and flow | Passing regression | Still needed |
|---|---|---|---|
| C01 · Spoofing | Bind provider identity to the signed subject (F2) | `StaffOIDCBackendTests.test_userinfo_must_match_signed_subject` | Approved provider and identity source record (R3) |
| C02 · Spoofing | Enforce staff login mode (F2) | `LocalStaffTests.test_sso_only_refuses_local_staff` | Selected login mode and emergency access approval (R3) |
| C03 · Spoofing | Distinguish new and existing accounts on acceptance (F3) | `VerificationFlowTests.test_concurrent_account_creation_does_not_sign_in_existing_user` | Recipient correction procedure (R1) |
| C04 · Spoofing | Replace private join links (F3) | `JoinLinkTests.test_new_link_replaces_the_old_one` | Approved link lifetimes and withdrawal policy (R1) |
| C05 · Tampering | Enforce seasonal membership under concurrent registration (F1) | `ConcurrentRegistrationTests.test_only_one_team_can_claim_the_same_coach` | Production database version and release rehearsal (D3) |
| C06 · Tampering | Apply deadlines to delegated uploads (F5) | `DocumentTests.test_link_respects_roster_deadline` | Approved regional dates and exceptions (R4) |
| C07 · Tampering | Require a reason for overriding unmet checks (F4) | `TransitionTests.test_unmet_checks_need_override_and_reason` | Reviewed exception record (R4) |
| C08 · Tampering | Separate CSV preview from import (F6) | `CsvImportTests.test_preview_creates_nothing_and_reports_errors` | Reconcile an import with the resulting roster (R4) |
| C09 · Repudiation | Log roster additions (F4) | `AdminPortalTeamTests.test_roster_add_member_is_logged` | Redacted records for staff changes, overrides and bulk actions (R4) |
| C10 · Repudiation | Preserve visibility of deleted teams in audit history (F4) | `DeleteTeamKeepsAuditTests.test_audit_admin_shows_deleted_teams` | Approved audit access and retention rules (R2) |
| C11 · Information disclosure | Limit sensitive answers by role (F4) | `CustomFieldTests.test_admin_shows_and_hides_sensitive_answers` | Approved field visibility matrix (R2) |
| C12 · Information disclosure | Scope exports to regions (F6) | `ExportTests.test_export_all_is_region_scoped` | Export recipients and disposal records (R2) |
| C13 · Information disclosure | Apply document review visibility (F5) | `DocumentTests.test_staff_visibility_and_review` | Document visibility settings and private storage evidence (D4) |
| C14 · Information disclosure | Limit caching of private link pages (F3) | `SecurityHeaderTests.test_private_links_are_not_cached_or_indexed` | Deployed proxy policy (D2) |
| C15 · Denial of service | Limit registration checks (F1) | `RegisterCheckTests.test_rate_limited` | Peak capacity and delivery monitoring (R5) |
| C16 · Denial of service | Apply login throttling (F2) | `LoginThrottleTests.test_lockout_after_failures` | Process count and cache topology (D3) |
| C17 · Elevation of privilege | Apply role changes on SSO login (F2) | `StaffOIDCBackendTests.test_removed_group_loses_role_at_next_login` | Offboarding interval and session policy (R3) |
| C18 · Elevation of privilege | Apply regional permissions to deletion (F4) | `AdminIntegrityTests.test_delete_requires_administrator_in_each_region` | Signed region assignments (R3) |
| C19 · Elevation of privilege | Restrict regional schedule administration (F6) | `CsvToolTests.test_organizer_only_edits_own_region_schedule` | Approved organizer list (R3) |
| C20 · Denial of service | Restore data and files consistently (F7) | No operational recovery evidence in the test run | Timed restore record (D5, R5) |

## Deployment evidence required

These checks translate the [production notes](../README.md#production-notes), [Compose guide](../deploy/compose/README.md) and [Helm guide](../charts/reg-portal/README.md) into acceptance criteria. They are not observations of production. Record which deployment path applies; do not require both.

| ID | Owner | Accept when the restricted release record contains |
|---|---|---|
| D1 | Release manager | Running image digest matched to the reviewed source, environment, deployment date and chart version or Compose image selection. A moving tag alone is insufficient. |
| D2 | Platform owner | Approved HTTPS origin, allowed hosts, trusted origins, proxy forwarding and upload size policy; confirmation that production debug is off, mail delivery is configured and secrets are managed separately from public configuration. Record references, not values. |
| D3 | Database owner | PostgreSQL major version, successful migrations and application health, worker count and shared cache evidence for multiple processes. Compose uses a migration service and cache table; Helm documents an init container and a single-replica storage default. |
| D4 | Data owner | Private uploads are on persistent storage outside public serving paths. Identify the Compose `portal-data` volume or Helm data claim, approved readers, backup coverage and disposal responsibility after uninstall. |
| D5 | Operations | A dated isolated restore from corresponding database and private media backups. Record elapsed time, recovery point and a successful sample document retrieval against the restored record. Compare with signed targets. A healthy `/healthz` alone only covers the app and database. |

## Reproduce the focused run

Use a trusted checkout of the recorded revision with its pinned requirements and a disposable PostgreSQL instance configured through `DATABASE_URL`. Run from the repository root in Bash:

```bash
DJANGO_DEBUG=1 python manage.py test -v 2 \
  accounts.tests.{StaffOIDCBackendTests,RoleScopeTests,LocalStaffTests} \
  teams.tests.{ConcurrentRegistrationTests,RegistrationTests,VerificationFlowTests,RosterTests,TransitionTests,AdminPortalTeamTests} \
  teams.tests.{LoginThrottleTests,RegisterCheckTests,CustomFieldTests,ExportTests,BulkActionTests,MoveTeamTests} \
  teams.tests.{DeleteTeamKeepsAuditTests,SeasonCodeTests,CsvImportTests,JoinLinkTests} \
  teams.test_admin_integrity documents.tests \
  core.tests.{SecurityHeaderTests,PrivacyRequestTests,CsvToolTests}
```

## Release decision

Before signing, identify the deployed revision and image digest. If the revision differs, refresh the evidence against that revision. Attach dated references to the owner records above in the restricted release record, not personal data or secrets in the repository. An independent reviewer should record the scope reviewed, outstanding exceptions, named risk owners and review dates. The release authority must explicitly accept remaining risks or defer release. No such approval is recorded here.
