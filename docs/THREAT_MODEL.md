# Competition Portal threat model — Phase 2

**Status:** Design review for CCDC registration. Based on the [portal guide](../README.md) and [product scope](SPEC.md), not an assessment of a live deployment. The controls below are requirements, not claims that every deployment meets them. Phase 3 grading and external payment processing are out of scope. Payment instructions and recorded payment status are in scope.

## What must be protected

| Asset | Required outcome |
|---|---|
| Staff and team identities, sessions, invitations and private links | Only the intended person or link holder can exercise the granted authority. A public team ID or season code grants none. |
| Student contact details, sensitive answers, resumes and releases | Limit collection, access, copies and retention to the competition purpose. Treat exports and backups as copies of the source data. |
| Team membership, eligibility, deadlines, payment status and approvals | Preserve the correct team, season and region through each change. Make exceptions attributable. |
| Role mappings, registration rules, payment instructions and signing secrets | Restrict changes to designated administrators or operators. Keep secrets out of exports and support records. |
| Audit history and service availability | Reconstruct consequential decisions and keep registration usable through deadlines. |

## Actors and authority

- **Visitor or prospective participant:** sees public information and may register during an open window. A private join link permits joining the designated team, not managing it.
- **Student:** an individual upload link grants access only to that student's upload task. **Captains and coaches** manage their own team's roster and documents within the applicable rules.
- **Viewer:** read-only within assigned regions. Sensitive answers are excluded, including in exports. Document visibility depends on the document type. **Grader** alone grants no staff portal access.
- **Organizer:** manages teams and schedules within assigned regions. Staff creation may bypass registration dates; it does not waive other rules absent an explicit exception.
- **Administrator:** manages configuration and staff access. **Operators** manage deployment, secrets, storage and recovery. Emergency access should be separately accountable.
- **External parties:** the identity provider asserts identity and groups; mail services and recipients handle private messages; authorized staff may take custody of downloaded files.

Consider both accidental mistakes and deliberate misuse by outsiders, participants, staff or people acting through another person's account. An authorized recipient can still mishandle data.

## Data flows and trust boundaries

| Flow | Boundary crossed | Decision at the boundary |
|---|---|---|
| F1. Browser → portal → registration database | Public input becomes a durable team record | Apply the season, region, registration window and team rules. Identify the permitted action independently of the displayed identifier. |
| F2. Staff browser ↔ identity provider ↔ portal; local staff → portal | External or local identity becomes a staff session | Establish identity separately from permissions. Apply current group mappings and region scope. Account for emergency access separately. |
| F3. Portal → mail service → recipient → portal | A private invitation or upload link leaves the portal | Limit each link to its purpose, subject and lifetime. Distinguish successful registration from email delivery. |
| F4. Team or staff browser → portal → database and audit history | A user requests a change to shared competition state | Check current authority and rules when saving. Record the actor, affected team and reason for exceptions. |
| F5. Uploader → portal → private storage → reviewer | Personal files enter storage and later leave it | Apply document type, size, ownership and visibility rules. Keep storage private and mediate downloads through the portal. |
| F6. Staff workstation ↔ portal via CSV or ZIP | Bulk records cross into or out of managed storage | Preview is not authorization to commit. Apply scope to every record and restrict exported fields and recipients. |
| F7. Database and private storage ↔ operator-managed backups | Live information is copied into a separate recovery environment | Protect both stores, retain them on an agreed schedule and restore them consistently. |

## STRIDE review

Each row describes a potential harm and the evidence a responsible owner should retain. These are not confirmed defects.

| Category | Potential harm | Control objective and evidence |
|---|---|---|
| Spoofing (F2, F3) | An action is attributed to the wrong staff member or participant. | Identity owner: document accepted identity sources, account lifecycle, link expiry and emergency access policy. |
| Tampering (F1, F4, F6) | A roster, approval or payment record no longer reflects the authorized decision. | Competition lead: reconcile saved records with import results, transitions and approved exceptions. |
| Repudiation (F2, F4, F6) | A disputed change cannot be attributed or explained. | Portal owner: retain time, actor, scope, decision and reason for privileged changes without recording private links or sensitive answers. |
| Information disclosure (F3, F5–F7) | Personal data reaches someone outside its intended audience. | Data owner: maintain a field and document access matrix, approved recipient list and deletion schedule covering downloaded copies. |
| Denial of service (F1, F3, F5, F7) | Participants cannot finish before a deadline. | Operations: record capacity expectations, delivery monitoring, recovery rehearsal results and a deadline exception process. |
| Elevation of privilege (F2, F4, F6) | A user gains responsibilities beyond their role or region. | Staff administrator: review effective access, including combined roles, all-region mappings and local emergency accounts, against approved assignments. |

## Residual risk register

All five decisions are **open**. These risks can remain even when the intended controls work. Owners are proposed responsibilities, not recorded sign-offs. See the [readiness report](SECURITY_ASSURANCE.md) for regression and deployment evidence.

| ID | Residual risk and consequence | Acceptance criteria before registration opens | Proposed owner |
|---|---|---|---|
| R1 | A forwarded link or shared mailbox can put a private action in the wrong hands. | Approve lifetimes by link purpose, recipient correction and withdrawal procedures. Record how support confirms a request and who may authorize it. | Identity owner |
| R2 | Downloads, emailed material, audit history and backup copies can outlive portal records. Disabling a question retains its answers. | Approve visibility, recipients, retention periods and disposal owners by data type, including resume exports and backups. Record how deletion requests and audit retention are reconciled. | Data owner |
| R3 | Staff changes may take time to reach every session or local account. | Reconcile effective roles, combined groups, region scope and emergency access against approved assignments. Set a maximum removal interval and document a completed offboarding review against it. | Staff administrator |
| R4 | Legitimate overrides or bulk changes can affect competitive fairness and lead to disputes. | Approve regional dates, exception authority and review deadlines. Reconcile a sample import and exception against final records and redacted audit history showing actor, time, scope, reason where required and outcome. | Competition lead |
| R5 | Mail, identity or storage outages can prevent timely registration. A database-only restore does not recover PDFs. | Approve downtime and data-loss limits. Record peak capacity, mail monitoring, a two-store recovery rehearsal within targets, participant communications and deadline decision authority. | Operations |

For each decision, retain the named approver, date, evidence reference and next review date in the restricted release record. If a criterion is unmet, record the remaining impact, compensating measure and exception expiry for explicit approval or defer release. Revisit before each season and whenever a new role, provider, document type, export audience or grading workflow changes who can see or change data.
