# Competition Portal (CCDC)

Team registration portal, set up for the **Collegiate Cyber Defense Competition (CCDC)** regionals
for the 2026–2027 season. It was built for C.I.R.C.U.S. and will serve it again later. Product spec:
[docs/SPEC.md](docs/SPEC.md).

**Phase 1:** seasons, regions, team self-registration with captain/coach email verification,
configurable team states and transitions, admin portal, Markdown payment page, staff SSO (any OIDC
provider) with group → role mapping, and the break-glass admin.

**Phase 2 (CCDC):** the nine CCDC regionals with the states each covers, per-region deadlines and
team rules (default 8 competitors + 4 alternates, at most 2 graduate students, one team per school),
roster reopen/lock for region leaders, documents (resumes, media releases) with student upload
links, and local staff accounts as an alternative to SSO.

### CCDC regionals

The regionals are seeded by `core/migrations/0009_ccdc_defaults.py`, and each region's states are
editable in **Admin → Season → Regions**. Registration suggests the regional from the school's
state.

| Regional | States |
|---|---|
| At Large | MT, WY, ND, SD, AK, HI |
| Mid-Atlantic | PA, NJ, DE, MD, DC, VA, WV |
| Mid-West | MN, WI, IA, MO, IL, IN, MI, OH, KY |
| Northeast | NY, VT, NH, ME, MA, RI, CT |
| Pacific Rim | WA, OR, ID |
| Rocky Mountain | UT, CO, NE, KS |
| Southeast | TN, NC, SC, GA, FL, AL, MS |
| Southwest | NM, TX, OK, AR, LA |
| Western | CA, NV, AZ |

The old Eastern region is turned off. "Nationals" is renamed National CCDC, and teams can't pick
it at registration.

### Branding

`[site] name` sets the site name (default "Competition Registration"). `[site] logo` sets an optional square
logo, as a static path. With no logo, the site and the admin show the name as text. To bring back
the CIRCUS branding later, set:

```ini
[site]
name = CIRCUS Portal
logo = img/logo-512.png
```

## Local development

```bash
python3.14 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env            # DJANGO_DEBUG=1, console email
.venv/bin/python manage.py migrate
.venv/bin/python manage.py createcachetable
.venv/bin/python manage.py createsuperuser   # break-glass admin
.venv/bin/python manage.py runserver
```

In debug mode, emails (verification links, coach invitations) are printed to the server console.

## Configuration

Settings come from environment variables or from an INI file, and environment
variables win. Copy `portal.ini.example` to `portal.ini`, or point
`PORTAL_CONFIG` at a file somewhere else, such as `/etc/registration/portal.ini`.
The file has these sections:

- `[site]`
- `[database]`
- `[auth]`
- `[sso]`
- `[email]`
- `[documents]`

A misspelled key stops the portal from starting, rather than being silently
ignored. Keep the file private: it can hold secrets. `portal.ini` is gitignored.

### Staff login: SSO or local accounts

`[auth] staff_login` takes one of three values:

| Value | Staff sign in with | Roles come from |
|---|---|---|
| `sso` | Single sign-on (`[sso]` must be set) | IdP groups |
| `local` | Email and password | Groups an administrator assigns |
| `both` | Either | Either |

The default is `sso` when `[sso]` is configured, and `local` otherwise.

To create a **local staff account**, use either:

- **Admin → Users → Add**: enter the email, name and groups. The person gets an
  email with a link to choose their password.
- The command line:
  ```bash
  .venv/bin/python manage.py addstaff lead@wccomps.org --name "Western lead" --group circus-org-west
  ```
  Add `--no-email` to print the link instead of emailing it.

Local accounts use the same **Role mappings** as SSO. For example, a mapping
from `circus-org-west` to Organizer, limited to Western, makes a region leader.
Once a local staff member sets a password, they can reset it like a team account.
If the first setup link expires or never arrives, select the account under **Users**
and choose **Email a set-password link**.

When `staff_login = sso`, local staff accounts can't sign in. The
`createsuperuser` break-glass account still can, unless `[auth] break_glass = false`.

```bash
.venv/bin/python manage.py test
```

## Where things live

| Path | What |
|---|---|
| `accounts/` | User model, local login + throttling, OIDC backend, `RoleMapping`, `roles.py` (role and region-scope checks) |
| `core/` | Configuration models (`Season`, `Region`, `TeamState`, `TeamTransition`, `PaymentPage`, `PresentationRole`, `PortalSettings`), the `AuditEvent` log, system email |
| `teams/` | `Team`, `TeamMember`, Team IDs, `services.py` (all registration, roster and transition rules), team-facing views, and `admin.py` (team management in the admin portal) |
| `/admin/` | The admin portal (Django admin with the Unfold theme): team management for Viewers and up, configuration for Administrators. |
| `templates/` | All pages. Styled only by [Pico CSS](https://picocss.com) from a CDN, with no custom stylesheet. Use Pico's semantic HTML (`article`, `hgroup`, `role="button"`, `.grid`) rather than adding classes. |

Default configuration (regions, states, transitions, presentation roles, role mappings, the 2026–2027
season, a payment page) is seeded by `core/migrations/0003_seed_defaults.py` and can be edited in `/admin/`.

## Roles

| Role | Gets |
|---|---|
| Administrator | The whole admin portal (`/admin/`): teams plus all configuration |
| Organizer | Admin portal team pages: edit details and payment, edit the roster, change status, change coach (within their region scope) |
| Viewer | Admin portal team pages, read-only (within their region scope) |
| Grader | No admin portal access. Grading portal arrives in Phase 3. **Not** a viewer, so grading stays blind. |

Teams only see their own team, on the main site's **Team Info** page (`/team/`).

Roles come from groups, mapped in **Admin → Role mappings**: the IdP's groups claim for SSO staff, or the groups an administrator assigns to a local staff account (see Configuration). A mapping with no regions
covers all regions. Reassign or remove mappings before deleting a region they reference.
Group membership is refreshed at every SSO login; mapping edits apply immediately.
The defaults are `circus-admins`, `circus-organizers`, `circus-graders` and `circus-viewers`. Rename them
to match your IdP.

## Staff SSO with Authentik

1. In Authentik, create an **OAuth2/OpenID Provider** (confidential client, signing key set so tokens are
   RS256) and an **Application** for it.
2. Redirect URI: `https://circus.wccomps.org/oidc/callback/`
3. Scopes: `openid`, `email`, `profile`. Authentik's default profile mapping includes `groups`.
4. Set in the environment:
   ```
   OIDC_DISCOVERY_URL=https://<authentik>/application/o/<app-slug>/.well-known/openid-configuration
   OIDC_RP_CLIENT_ID=...
   OIDC_RP_CLIENT_SECRET=...
   ```
If configuring endpoints manually instead of using discovery, set `OIDC_OP_ISSUER` to the provider's
exact issuer URL. If groups arrive under a different claim, set
`OIDC_GROUPS_CLAIM`. Staff users are matched on the provider's `(iss, sub)`, not email. An SSO login whose
email already belongs to a team account is refused.

## Registration questions

Administrators add extra questions under **Admin → Season → Registration
questions**, for example dietary restrictions. Each question:

- is asked **once per team** or of **each person**. Person questions go to every
  player, and to the coach as well if "ask coach" is ticked.
- has a type: short or long text, yes/no, pick one, pick any, number or date.
- can be **required**. Required questions are enforced on the team's forms, and
  any missing answers appear on the team's checklist.
- can be marked **sensitive** (medical and the like). Viewers don't see sensitive
  answers in the portal or in exports.

Teams answer questions when they register, when they add or edit members, and on
**Team Info → Edit team details**. Coaches answer when they accept their
invitation. Staff can edit answers on the team page. The **Export people as CSV**
action produces one row per person, which works as a catering list.

Answers are stored as JSON on the team or member and keyed by the question's key,
so turning a question off keeps its answers.

## Region schedules, deadlines and team rules

**Admin → Teams → Region schedules** holds one row per region per season. Region
leaders (Organizers mapped to specific regions) edit their own regions, and
Administrators edit all of them. Each row sets:

- **Registration opens / closes.** New teams can only pick regions that are open.
- **Roster deadline.** After it, teams can't change members, answers or documents.
- **Team rules:** competitors, alternates, graduate students and one team per
  school. A blank field uses the defaults in Portal settings.

On a team's admin page, the **Roster** card lets a region leader **reopen** the
roster until a date (for example, after the deadline), **lock** it, or go back to
following the deadline. Each change is logged on the timeline and emailed to the
coach and the captain.

## Adding teams as an organizer

Organizers can add teams in their own regions, and Administrators can add them in any region.
Registration deadlines don't apply, but the other checks still do: team rules, each person on only
one active team per season, and one team per school (the Add team page has an override for the
last).

- **One team:** **Admin → Teams → Teams → +** opens the Add team page, for the school, region,
  captain and coaches. Teams need one coach and can have two by default. Regional
  rules can override both numbers. Add players on the team page afterwards.
- **Many teams:** **Teams → ⋯ → Import CSV**. Use one row per person, with the columns
  `team, school_name, school_city, school_state, region, role, name, email, graduate`. Rows that
  share a `team` value form one team. `role` is `captain`, `coach`, `member` or `alternate`.
  The page has a template to download. **Check file** previews every team and creates nothing.
  **Import** then creates the teams that passed and skips the rest.

The captain and coach of a team added this way are emailed links to set up their accounts. If you
switch that off, use **Resend** on the team page later. Registration question answers aren't part
of the CSV. Teams fill them in on Team Info.

## CSV import and export: regions, schedules and events

**Regions**, **Region schedules** and **Events** each have **Export CSV** and **Import CSV** in
the list's **⋯** menu. Each import page lists its columns and has a template to download. An
export is already in the import format, so you can edit it in a spreadsheet and import it again.

- **Matching:** imports update existing records and add new ones. Regions match on `code`,
  schedules on `season` + `region`, and events on `id` (leave `id` blank to add an event).
- **Dates:** written like `2027-01-09 23:59`, in the portal's time zone. A date on its own means
  the start of that day for opening dates and the end of the day for deadlines and end dates.
  Exports include the time and UTC offset even when an event displays dates only.
- **Preview:** **Check file** previews every row and saves nothing. **Import** then saves the
  rows that passed and skips the rest.
- **Event regions:** an event can belong to several regions, but import sets one region per
  event (the first listed). Add any others in the admin. Re-importing an export leaves an
  event's regions alone if they haven't changed.
- **Who can import:** organizers can import schedules for their own regions only. Regions and
  events are admin-only.

## Documents (resumes, media releases)

Administrators set up **Document types** under Season. A type is either
needed from each person (students, and optionally the coach) or once per team.
It can be required, can include a blank form to download, and can be made
visible to Viewers.

- **Uploads** are PDF only (checked by content) and have a size limit for each
  type. Files are stored on local disk in `PRIVATE_MEDIA_ROOT`, which is
  outside the web root, and are only served through permission-checked
  downloads. Back that directory up. Never expose it through the web server.
  Raise your proxy's request size limit (for example nginx
  `client_max_body_size 12m`).
- **Who uploads:** the captain and coach can upload for anyone on the team,
  from Team Info → Documents. They can also **email an upload link** to a
  student. The link opens a page, with no account needed, where that student
  uploads only their own documents. It expires after 30 days and stops working
  if the student's email changes. The portal only sends a student a link when
  they can still upload. Organizers can upload directly after a deadline.
- **Review:** in **Admin → Teams → Documents**, staff accept or reject uploads.
  A rejection emails the team with your note. Missing or rejected required
  documents appear on the team checklist.
- **Resume book:** filter Documents by type *Resume* and by region, select all,
  and run **Download selected as ZIP**.

When a document or submission is deleted, the portal removes its file after the database
change commits. A shared blank form stays available until the last region requesting it
removes the form. If storage is unavailable, run `python manage.py retry_file_deletions`
with the same private storage mounted after service is restored. The command exits with
an error if any attempted deletions failed; it can also run periodically.
If a queued file is already missing, first verify that the **correct volume**
is mounted, not just that the storage directory exists. Then run
`python manage.py retry_file_deletions --confirm-storage-online` to clear those missing paths.
Don't use this option in scheduled jobs: an offline volume can look empty.

Before rolling back **either the application image or the database migrations**, pause
writes and run `python manage.py retry_file_deletions` from the outgoing image with
the correct private storage mounted. Resolve any errors before rolling back. Older
images cannot drain pending blank form checks, even if you leave the schema in place.

## Styling

- **Logo:** `static/img/logo.webp` (1024px original), with PNG sizes generated from it: `favicon-32.png`,
  `favicon-64.png`, `apple-touch-icon.png` and `logo-512.png`. To change the logo, replace these files.
- **Public, team and staff pages:** Pico CSS 2.1.1, Source Serif 4 and the portal styles are served
  locally. Light and dark mode follow the visitor's system setting. Team status and event category
  markers use the colours chosen in the admin portal.
- **Configuration pages:** [django-unfold](https://unfoldadmin.com), set up in `UNFOLD` in `registration/settings.py`
  (logo, sidebar groups, Tailwind's red palette to match, "Development" badge when `DJANGO_DEBUG` is on). It's installed as
  `unfold.apps.BasicAppConfig` on purpose: Unfold's default app config replaces `admin.site`, which would drop the
  role-based access check in `registration/admin_site.py`.

## Production notes

- Set `DJANGO_SECRET_KEY`, `DJANGO_ALLOWED_HOSTS`, `DJANGO_CSRF_TRUSTED_ORIGINS`, `SITE_URL`,
  `DATABASE_URL` (Postgres), and the `EMAIL_*` settings. See `.env.example`.
- Run `manage.py collectstatic` for each release before starting gunicorn behind a TLS proxy.
  The container build runs collection automatically. Include any configured `SITE_LOGO`
  in the static files before collection or the portal displays the site name instead.
  Set `BEHIND_PROXY=true` when the proxy sends `X-Forwarded-Proto`.
- Use `/livez` for process liveness and `/healthz` for readiness. Only readiness requires the
  database to answer. Both endpoints accept any Host header for load balancers and Kubernetes.

### Container image and Helm chart

GitHub Actions (`.github/workflows/build.yml`) runs on every push:

- runs the tests
- lints the chart
- builds the image for amd64 and arm64
- pushes the image to `ghcr.io/wccomps/reg-portal`, tagged only with the short commit hash
  (e.g. `:sha-6168900`). Branch names aren't used as tags, because they would move.

Pull requests build the image without pushing it.

**Releases.** Push a tag like `v0.1.0`:

```bash
git tag v0.1.0 && git push origin v0.1.0
```

The workflow tags the image `:0.1.0`, `:0.1` and `:latest`, then publishes chart `0.1.0` to
`oci://ghcr.io/wccomps/charts/reg-portal`. That chart installs exactly image `0.1.0`. The chart is
only published once its image has been pushed, so each chart version has a matching image.

```bash
docker build -t reg-portal .
docker run --rm -p 8000:8000 -e DJANGO_SECRET_KEY=change-me -e DJANGO_ALLOWED_HOSTS=localhost \
  -e RUN_MIGRATIONS=true -v portal-data:/data reg-portal
```

The image keeps uploads and the default SQLite database in `/data`. To run a management
command, pass it as `manage.py …`. For Kubernetes, see [charts/reg-portal](charts/reg-portal/README.md).
For one host with PostgreSQL, use Docker Compose: see [deploy/compose](deploy/compose/README.md).
- Login throttling uses a database cache shared by all workers. The image's migration step
  runs `manage.py createcachetable`; run it after `manage.py migrate` when deploying manually.
