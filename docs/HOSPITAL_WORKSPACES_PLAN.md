# Hospital workspaces and self-service onboarding

**Status** — Platform roles are live. The staff-onboarding and treating-doctor changes are prepared for review. Workspace capture and review remain off by default.

## Goal

A platform superadmin can invite a new hospital owner by email from the website. The owner can then configure their own hospital, add or remove a logo, invite doctors and assistants, set rotation dates, create OPDs and camps, and connect or reconnect their hospital’s Google Drive. Onboarding another hospital uses the same workflow each time.

### What already exists

- [x] Google sign-in with verified identities, explicit clinical review permission, and time-limited assistant access.
- [x] Location-specific case numbers, consent-gated photo capture, same-day retakes, private photo delivery, thumbnails, and dated comparison.
- [x] A private Drive integration with a clinic-level credential and a command-line authorization flow. Synthetic Drive verification is documented in [Google Drive setup](GOOGLE_DRIVE_SETUP.md).
- [x] A shared application theme and a fixed Anand Hospital logo.
- [ ] Hospital workspaces, membership-scoped permissions, doctor assignments, and OPD or camp teams.
- [ ] Platform superadmin bootstrap, self-service owner invitations, branding, and per-hospital Drive onboarding.
- [ ] Tenant-isolation verification, legacy migration, and production rollout for this feature.

### Implemented in the development slice

- [x] Hospital roles and owner/staff invitations, Google subject binding, application MFA for management, suspension, and scoped audit records.
- [x] Hospital logo upload, sites, OPDs/camps, rotations, capture, encounter sharing, and hospital-scoped clinical pages and photo delivery.
- [x] Browser Drive consent, encrypted credentials, synthetic verification code, cancellation, and same-account reconnect with replay and stale-version checks.
- [x] On the isolated localhost pilot, accepted a test owner invitation after MFA, connected its test Drive, and verified a real synthetic upload, byte-for-byte protected retrieval, thumbnail delivery, and anonymous denial. Removed the synthetic file and rolled back the smoke-test records.
- [ ] Provision the initial designated account and verify its Google identity and MFA in the approved environment.
- [ ] Provision the pilot OAuth client and verify recovery and tenant isolation with real Google test accounts.
- [ ] Complete legacy mapping, backup and restore verification, and production rollout.

## Roles and boundaries

| Role | Scope | Default authority |
| --- | --- | --- |
| Platform superadmin | Platform | Create and suspend workspaces, invite hospital administrators, and review records in the selected active hospital with MFA when clinical access is enabled. |
| Hospital administrator | One hospital | Manage branding, doctors and assistants, the default doctor, rotations, OPDs and camps, and Drive setup. Platform administrators issue hospital administrator invitations. |
| Existing hospital access manager | One hospital | Manage doctors, assistants, and rotations within an existing delegation. |
| Doctor | One hospital | Open assigned or explicitly shared visits, capture for assigned visits, and share visits they’re authorized to share. |
| Assistant | One hospital and an active assignment | Capture and submit with consent. Can open their own submission confirmation during active access. |
| Hospital clinical reviewer | One hospital | Review all visits in that hospital when the owner specifically grants this permission. |

One Google identity can hold multiple memberships. The superintendent can own or manage Anand Hospital and be a visiting doctor at Tribhuvandas Foundation on the same sign-in. His Anand permissions apply only in Anand. A new hospital owner can run their own workspace with equivalent controls. The header always identifies the current hospital; switching workspaces requires active membership.

Platform superadmin is an application role, separate from Django’s unrestricted `is_superuser`. A platform superadmin who also treats patients uses a hospital membership for clinical submissions. The platform dashboard shows operational controls. Clinical review opens within a selected hospital and is audited. Restrict the Django console to separately controlled infrastructure operators and include its routes, actions, searches, and exports in the isolation review.

## Proposed clinical workflow

1. Sign in, choose a hospital if you have multiple memberships, then select an active OPD or camp. An OPD or camp belongs to a hospital and can optionally specify a physical site.
2. Enter or confirm the patient’s hospital-issued case number. Link the visit to that hospital’s case and an eligible treating doctor. Dates and rotations use the hospital time zone, with Asia/Kolkata the starting default for existing sites.
3. Require consent before capture and on submission. An assigned assistant can take and submit photos. The treating doctor can use the same workflow. Store the treating doctor and actual uploader separately.
4. Keep each photo submission and its actor and timestamp. Continue grouping valid retakes under the same visit. Use the encounter as the grouping boundary when a day has distinct OPDs or camps so separate care episodes cannot grant access to each other’s images.
5. A doctor reviews their assigned visits and any visits shared with them. A grant applies to named visits in the same hospital, has an expiry, and can be revoked. Search, Recent visits, photo delivery, and comparison check access to each visit independently. An assistant’s rotation end blocks subsequent submission without altering historical authorship.

For assistants, the case lookup supports submission to an authorized assignment. It reveals only the minimum needed to associate the case and gives no access to photos or visit history. Define the exact case confirmation details before shipping this screen.

## Implementation checklist

### 1. Workspace foundation and access enforcement

- [ ] Add models for hospitals and physical sites, hospital memberships and scoped permissions, owner/staff invitations, OPDs or camps and their teams, assignments with start/end times, visit-level review grants, branding, and storage connections.
- [ ] Add explicit hospital ownership for clinical records, thumbnails, and audit events. Enforce coherent relationships between hospital, patient, visit, site, event, member, and photo at the database and service layers. Scope case-number uniqueness to the configured hospital or site namespace. Never infer identity across hospitals from an identical number.
- [ ] Use an opaque workspace ID on each workspace route and resolve it against the authenticated user’s active membership. Bind form actions and background jobs to that same workspace so switching hospitals in a second tab cannot redirect the first tab’s writes. Treat all identifiers and form values as untrusted. Check tenant scope and role on every request, task, and write. Log audit IDs and action categories with scoped access to the logs.
- [ ] Use one authorization policy for list and detail queries, thumbnails, originals, comparisons, submission confirmations, storage actions, and admin endpoints. Apply permission predicates before counting, grouping photos, loading bytes, or resolving Drive connections. Use an opaque identifier and a consistent response for out-of-scope objects.
- [ ] Keep explicit Django scoping as the primary protection. Evaluate PostgreSQL row-level security as a second layer with a non-bypass runtime role. If enabled, prove transaction-scoped context cannot leak between pooled requests, and test worker and admin paths separately. Use the existing direct connection for schema migrations.
- [ ] Verify old sessions lose access immediately after a membership, visit grant, or rotation is revoked or expires. Prevent cross-hospital or out-of-role escalation through bulk actions, stale browser forms, invitation changes, or background jobs.

### 2. Bootstrap and self-service hospital onboarding

- [ ] Bootstrap the initial platform superadmin through the restricted, idempotent operator command using private configuration. Keep the configured address outside tracked Markdown, fixtures, client code, logs, and migrations.
- [x] Allow active platform superadmins to invite additional platform superadmins and revoke pending invitations from **Platform administrators**, including while hospital workspaces are disabled.
- [x] Keep hospital administrator invitations independent from revoked platform roles. Require the separate **Manage hospitals** flow and deny platform administration to hospital administrators.
- [x] Let hospital administrators select a default treating doctor and use the active rotation to scope the assistant's doctor dropdown.
- [ ] Confirm each address controls the intended verified Google identity before granting privileges, then bind the role to Google’s stable subject identifier. Check custom-domain identity ownership explicitly. If a configured address is an alias or shared mailbox, resolve its identity privately before enabling privileged access. Require MFA for platform superadmins and hospital owners, with a documented recovery path and verification before production.
- [ ] Give platform superadmins a **Hospitals** page to create a workspace and enter the first owner’s email. Produce a time-limited, single-use invite bound to the workspace and verified recipient. Support resend and revocation. Use explicit send actions or a copyable invite with minimal content.
- [ ] Build the owner’s setup checklist with hospital name and time zone, optional logo, optional staff invitations, and Drive readiness. The owner can finish and use the workspace without developer intervention. Define when the last owner can transfer ownership and how platform support recovers a workspace without granting itself clinical access.
- [ ] Give owners screens to invite, suspend, and reinstate doctors and assistants, delegate access management, change rotations, and create OPDs or camps. Scope every user picker and permission change to that workspace. Provide an auditable preview for bulk invites or changes.
- [ ] Keep platform branding on public sign-in. Show the active hospital’s name and optional logo after sign-in. Use the existing Anand logo for its workspace once mapped. Re-encode bounded PNG/JPEG assets, strip metadata, and use a same-origin branding route. A hospital with no logo displays its name.
- [ ] Demo acceptance: a platform superadmin creates a second hospital, invites its owner, and that owner configures everything in the browser, adds staff, and opens an OPD or camp without a code change or a deployment.

### 3. OPDs, camps, rotations, and visit sharing

- [ ] Add owner screens to create, schedule, assign staff to, and archive OPDs or camps. Preserve historical labels and assignments when an event is archived. Support regular OPDs and one-off camps through the same workspace model.
- [ ] Support flexible date ranges so hospitals decide whether rotations are weekly, fortnightly, monthly, or irregular. Validate the assistant and doctor’s active memberships, eligible roles, and event context. Check the effective interval again at submission.
- [ ] Add treating-doctor assignment and a consent-gated doctor capture path. Record who assigned or changed the treating doctor, who captured the photos, and who submitted them. Keep upload idempotency, validation, quotas, and rollback cleanup.
- [ ] Add a visit-sharing screen with a same-hospital doctor picker, an expiry, and revoke. Give a replacement treating doctor access to the visit they take over through an audited action. Share earlier visits as needed. Every photo selected for comparison must pass its own authorization check before metadata or bytes are shown.
- [ ] Extend recent visits, search, details, comparisons, and photo endpoints to the same rules. Keep search filters in protected POST forms. Retain the latest-two-day comparison layout and existing appearance controls.

### 4. Connect and reconnect a hospital’s Google Drive

#### What the owner sees

1. Open **Hospital settings → Photo storage → Connect Google Drive**. The page explains that originals use the selected hospital Google account’s My Drive storage. It shows the expected account and that Google sign-in and Drive storage authorization are separate actions.
2. Choose the hospital-controlled Gmail or Google Workspace account on Google’s screen and approve the limited Drive access. The hospital can designate a verified storage custodian if its owner uses a different account. Doctors and assistants can use the app without connecting their own Drives.
3. Return to the workspace. Show **Connected** after verifying the right account, private app-managed folder, and a synthetic write/read/delete check. Display available capacity if Google supplies it. Show clear actions for canceled consent, a wrong account, low capacity, or policy restrictions.
4. Use **Reconnect Google Drive** if authorization is revoked. The owner selects the original storage account. Existing file links resume working after the app verifies the pre-existing root and a known file. A different Drive is a separate change reviewed by the owner, with the old connection retained for its existing photos.

#### Implementation and recovery

- [ ] Configure a dedicated server-side Google OAuth Web client for storage with a fixed HTTPS callback, separate from Google login. Request offline access, `drive.file`, and the minimum identity scopes needed to verify the storage account. Use server-only code exchange, PKCE, a short-lived single-use state tied to the signed-in actor, session, hospital, expected account, and operation, plus ID-token validation including issuer, audience, expiry, and nonce. Recheck permission at callback. Suppress query strings and secrets in callback logs. Confirm Google publishing and external-account consent requirements before enabling client onboarding. External OAuth apps in Testing can receive short-lived refresh tokens for Drive scopes. [Web OAuth](https://developers.google.com/identity/protocols/oauth2/web-server) · [Google OIDC](https://developers.google.com/identity/openid-connect/reference) · [Drive scopes](https://developers.google.com/workspace/drive/api/guides/api-specific-auth) · [Token lifetime](https://developers.google.com/identity/protocols/oauth2) · [OAuth security guidance](https://www.rfc-editor.org/rfc/rfc9700.html)
- [ ] Verify the Google subject and approved account on every connection attempt. For new workspaces, propose one active My Drive storage account per hospital. Require a separately approved account if the same Google account is already connected to another hospital. Verify account capacity or the ability to upload before activation. Workspace policy may require approval from its Google administrator. [Drive account information](https://developers.google.com/workspace/drive/api/reference/rest/v3/about/get) · [Drive ownership](https://developers.google.com/workspace/drive/api/guides/about-files)
- [ ] Store refresh material only on the server with authenticated encryption and a versioned key held outside the database. Bind encrypted credential records to the hospital and connection. Keep encryption keys recoverable through a restricted recovery process. Protect token rotation and activation with an atomic version check so a late callback or refresh cannot overwrite a newer working connection.
- [ ] Use a stable internal storage-connection ID on each original photo. Validate hospital, connection, and file ownership before reading or writing. Create a private root using stable app metadata so retries can find it, and restrict new operations to app-managed files. Verify inherited sharing before enabling uploads. Use opaque paths for new hospitals. Preserve existing private folder names and file IDs through legacy handling.
- [ ] Persist a short-lived connection attempt before doing external work. Stage new credentials, verify the existing root and a same-connection probe on reconnect, then activate atomically. Replaying a callback, retrying a timeout, or opening concurrent setup tabs must not produce duplicate active connections or roots. Clean up only verified temporary objects belonging to that attempt. Keep reconciliation counters free of patient data.
- [ ] **Canceled or incomplete authorization:** expire the attempt and show **Try again**. Preserve any currently working connection and existing records. Start a fresh OAuth session for the retry. A callback without the required scope or usable refresh material must not replace a working connection.
- [ ] **Revoked or expired authorization:** classify permanent refresh failures into **Reconnect required**, stop retrying revoked credentials, and notify the hospital owner with no clinical content. Keep photos and file references intact. Keep available authorized thumbnails and mark originals temporarily unavailable. Block uploads that cannot be persisted, keep captures in the open page for retry through the existing submission ID, and avoid false success or partial visits.
- [ ] **Transient outage or quota issue:** distinguish rate limits, timeouts, temporary provider failures, and full storage. Use bounded retries for safe operations, preserve healthy credentials, and report what the owner can resolve. Use app-generated identifiers and reconciliation for ambiguous writes. Keep patient upload quota checks, and show a capacity warning when reliable account quota data is available.
- [ ] **Connection replacement or offboarding:** require owner confirmation and a documented export or transfer decision. New writes may move to a newly verified connection once approved. Historical reads still use their original connection until a verified migration to the new account completes. Preserve the distinction between revoking authorization and deleting files, and keep retention decisions under hospital control.

### 5. Existing data and rollout

- [ ] Confirm whether Anand and Tribhuvandas Foundation should start as distinct workspaces. Map every current site, case namespace, account, grant, and Drive location before migration. Require human review for ambiguous assignments. Preserve current patient identifiers, photos, thumbs, visit numbers, consent, uploaders, and audit history.
- [ ] Give each legacy photo an explicit tenant-bound storage reference to its existing backend and file. Keep the legacy connector tightly scoped to approved mappings while historical data remains in the existing Drive. Test whether the new Web client can verify the old root and a known file under its actual granted permissions. Keep an independently verified legacy read path or use a reviewed migration with checksums if it cannot. Do not assume a different OAuth client or Google account inherits file access.
- [ ] Plan additive schema changes, a dry-run inventory with aggregate counts, a narrowly scoped backfill, discrepancy checks, and a tenant feature flag. Prepare the ability to halt onboarding or uploads without losing data. Document rollback after tenant-only writes, restore steps, and how remapped permissions are validated. Avoid automatic reassignment of historical treating doctors. Route unassigned legacy records to explicitly authorized clinical reviewers for resolution.
- [ ] Validate migrations in CI and on an isolated schema-only database with synthetic data. Test with two hospitals, overlapping case numbers, overlapping staff memberships, separate storage accounts, and no copied patient records. Pilot external onboarding only after the current [deployment gates](DEPLOYMENT.md#release-gates) are verified. Run the [storage backup and restore procedure](STORAGE.md) for database, photo files, manifest, and credential recovery before enabling real client records.
- [ ] Run a staged rollout with a synthetic owner, then an authorized pilot hospital. Verify the existing workflow, user onboarding, Android and iPhone capture, theme and logo, reconnect, and offboarding. Review privacy notices and the hospital’s data handling requirements before onboarding actual patients.

## Release test matrix

| Test | Required result |
| --- | --- |
| Anand owner changes another hospital’s staff, roles, logo, Drive, or camp by URL, form, or direct identifier | Rejected on the server. The other workspace is unaffected. |
| A clinician with two memberships opens an older tab after switching workspaces | Every action is checked against its own intended hospital and current membership. No cross-workspace update occurs. |
| A photo ID, thumbnail URL, or visit ID is copied from another hospital, or an unauthorized photo ID is sent in a comparison | No image, metadata, counts, or identifying information are returned. |
| A role or visit grant is revoked, an assistant rotation ends, or an invitation expires | An already signed-in session loses the affected action immediately. Existing records and authorship are preserved. |
| A platform superadmin requests records from an active hospital | MFA and workspace clinical rollout are required. Each URL is scoped to one hospital. Hospital administrators still need clinical permission. |
| An owner invitation is forwarded, accepted twice, or presented by an unverified Google identity | It cannot create an extra membership or be accepted by a different identity. |
| A different Google account accepts a storage consent prompt, consent is canceled, or permission is revoked | The wrong account cannot activate. Cancellation preserves the connection. Revocation gives an actionable reconnect state. |
| OAuth callback is replayed, expired, issued to the wrong workspace, or received after another reconnect | No credential overwrite, duplicate root, or cross-hospital activation. |
| Drive is full, a multi-photo upload fails midway, or the browser retries twice | No false success, orphaned records, duplicate submission, or fallback to another hospital’s Drive. |
| A logo is oversized, malformed, or removed | Invalid files are rejected. The hospital name remains usable across light and dark themes. |
| A different Google account is approved for future uploads | Existing photos still resolve through their original verified connection. |
| Encrypted backup is restored into an isolated environment | An authorized reviewer can open a restored visit and compare its photos. Other workspaces remain isolated. |

## Operator handoff for the first synthetic pilot

1. In a platform-controlled Google Cloud project for storage authorization, enable the Drive API and create a Web application OAuth client for the pilot. Register the pilot’s HTTPS URL ending in `/workspaces/drive/callback/`. Review Google’s publishing and consent settings. Keep the existing Google login and legacy Drive credentials separate.
2. Set the client ID, client secret, callback URL, and one or more Fernet keys in private deployment configuration using the variable names in [the example environment](../.env.example). Store keys newest first. Include restoration of the secrets in the recovery procedure. Verify that hosting and proxy logs suppress OAuth callback query strings before running real credentials through the callback.
3. Point the pilot at an isolated database and verify Django checks, migrations, and the synthetic workflow before enabling `HOSPITAL_WORKSPACES_ENABLED`. Use a dedicated Google test account for Drive. Exercise cancellation, repeat consent, full upload, comparison, revocation, and reconnection to the original folder.
4. For the approved deployment, set `PLATFORM_SUPERADMIN_EMAILS` privately to the initial designated address. Run `python manage.py bootstrap_platform_admins` against the intended database. The recipient signs in with the exact invited Google identity, sets up two-factor authentication if needed, signs in again with MFA, and uses **Activate platform administrator access**. Use **Platform administrators** on the homepage to invite additional administrators and ask them to sign in. These steps grant platform access only.
5. Confirm the Anand and Tribhuvandas mapping and historical access before any migration of existing records. Review the encrypted database and photo restore and approve the manual production release. Run the first external hospital onboarding with a synthetic case and review its isolation and Drive recovery before admitting actual patients.

The current connection flow supports the original owner reconnecting the same Google account. Automated migration to a replacement storage account, cross-hospital sharing, and importing current clinical data are separate rollout decisions.

For a localhost-only synthetic pilot, Django debug mode and an explicit `HOSPITAL_DRIVE_ALLOW_LOCAL_HTTP=true` setting allow a loopback callback. Bind the pilot only to loopback, disable loading live environment files, use a separate SQLite database and keys, and suppress callback query logging. An isolated local pilot can use a dedicated test OAuth client for both test callbacks. Production uses a dedicated storage client, separate from the sign-in client. Use a separate Google test account before exercising grant revocation. [Google loopback redirect guidance](https://developers.google.com/identity/protocols/oauth2/web-server#creatingcred)

## Decisions to confirm before implementation

| Decision | Proposed starting policy |
| --- | --- |
| Existing hospital mapping | Separate Anand and Tribhuvandas workspaces if confirmed by the operator. Map existing Drive references explicitly. |
| Superintendent clinical visibility | Optional hospital-wide clinical review permission. Staff management alone does not confer it. |
| Staff sharing | Visit-specific and revocable. Hospital owners can define grant defaults, with a finite default duration and audit trail. |
| Case number namespace | Hospital-issued by default. Keep existing site-based identity keys until their owners confirm a consolidation rule. |
| Drive account responsibility | The hospital selects and controls its Google account. Document who can access the app-managed folder directly, who owns recovery, and what happens when the account custodian leaves. |
| Brand default | Hospital name alone works. No public tenant directory or logo upload required. |

## Progress record

| Date | Update | Evidence | Next |
| --- | --- | --- | --- |
| 2026-12-09 | Initial proposal mapped against current code and documentation. | [SPEC](../SPEC.md), [authorization](../users/access.py), [models](../users/models.py), [Drive setup](GOOGLE_DRIVE_SETUP.md), and [release gates](DEPLOYMENT.md#release-gates). | Review decisions, then open the workspace foundation change. |
| 2026-12-09 | Added disabled-by-default workspaces, owner and staff onboarding, clinical scoping, and browser Drive setup. | [Workspace access policy](../users/workspace_access.py), [storage connection flow](../users/workspace_drive_views.py), and [synthetic tests](../users/test_workspaces.py). | Complete PostgreSQL CI and verify the external Google OAuth flow against an isolated pilot. |
| 2026-12-09 | Verified Google sign-in, authenticator enrollment, owner invitation acceptance, and photo delivery through a connected test Drive on localhost. | [PR #19](https://github.com/devanshshah-tech/Prognos/pull/19) and the local synthetic upload, exact read-back, thumbnail, and access-denial smoke checks. | Verify real reconnect after revocation in the isolated pilot and complete production configuration and restore verification. |

For each implementation increment, record the PR or commit, synthetic tests, deployment status, and any blocker in this table. Check off a task after its acceptance evidence is available.
