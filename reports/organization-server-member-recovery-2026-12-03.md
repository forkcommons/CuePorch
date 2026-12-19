# Server organization member sign-in recovery

Status: implementation complete on the accepted lifecycle main; exact-head Acceptance CI passed; pull request open, mergeable, and awaiting independent review. Not self-merged.

- Pull request: https://github.com/forkcommons/CuePorch/pull/317
- Branch: `feat/organization-server-member-recovery-1203`
- Base: `main` at `b4d1f792f4487c37dc170b4f59d4b09d53259208` (merge of #316)
- Head: `bc93a59d51930767519fde976fde5ed330915fd7`
- Worktree: `work/cueporch-org-server-recovery-1203`

The branch was rebased once onto the merged lifecycle base. The earlier local checkpoint was never pushed, so no published history was rewritten.

## Outcome

The Owner of the configured HTTPS server organization can recover one active member's organization sign-in with an explicit, cancellable, single-use reset link.

The Owner can:

- issue a single-use organization sign-in reset link for one active, non-owner member who already has an organization credential;
- cancel a pending reset link without ending any organization session;
- replace a pending reset link by issuing a new one, which invalidates the previous link.

The member can redeem the link once on the canonical HTTPS origin. Redemption changes only that member's organization login and password hash, deletes only that member's organization sessions, consumes the reset invitation, and leaves every workspace account, role, session, file, content right, and access decision unchanged.

Suspension and removal invalidate a pending reset through the lifecycle authority revocation. Reactivation restores eligibility only; the old reset link does not return. Issue, cancel, invitation cancellation, and active-member removal keep separate routes and intents.

## Server contract

Two same-origin, Owner-only routes are added to the configured server surface:

- `POST /api/team/organization/members/<target>/sign-in/reset`
- `DELETE /api/team/organization/members/<target>/sign-in/reset`

Both require the existing canonical HTTPS origin, JSON mutation checks, the `X-CuePorch-Team: 1` marker, and the organization Owner. They re-check the stable workspace anchor before mutation. A desktop bearer token does not authorize either route, and the routes do not exist without the configured HTTPS server origin.

The reset row is the existing organization recovery contract: an `organization_invitation` with `purpose='credential'`, `reset=1`, a hashed token, and a seven-day expiry. The server route shares `_store_sign_in_reset` with the existing desktop organization reset so both surfaces keep the same single-use semantics.

Issuance audits `sign_in_reset_issued`; cancellation audits `sign_in_reset_canceled`; redemption keeps the existing `sign_in_reset` audit. Neither the invitation page, roster, response body, nor audit detail exposes the reset token. The response returns the link only to the authenticated Owner, with no session cookie.

The existing join route continues to perform redemption. It requires an active member and a credential invitation marked as a reset, updates only `organization_member.login` and `password_hash`, deletes that member's `organization_session` rows and the invitation, and returns no cookie.

## Roster, lifecycle, and documentation

The roster shows **Reset organization sign-in** for an active non-owner member with a credential and **Cancel reset link** while a reset is pending. It keeps the lifecycle controls from the accepted base: **Suspend** for active members, **Reactivate** for suspended members, **Remove** on the explicit remove route, and **Cancel invitation** only for pending invitations. The invitation panel uses reset-specific wording and explains that current sessions stay signed in until redemption, redemption ends that member's organization sessions, and the link expires, is replaced, is canceled, or is invalidated by suspension or removal.

`OPERATIONS.md` and `USER-MANUAL.md` document the Owner issue/cancel flow, session timing, expiry, invalidation on suspension or removal, and workspace isolation. They keep server account links and derived grants outside this slice and make no deployment claim.

## Verification

`acceptance/test_organization_server_access.py` adds an end-to-end synthetic HTTPS check covering:

- Owner-only authority, anonymous refusal, missing Team marker, wrong Host, cross-origin refusal, operator bearer refusal, and a changed workspace anchor;
- owner, invited, and non-pending cancellation refusals;
- canonical HTTPS reset URL shape, fixed-length token, no session cookie, no token in the page or audit detail, hash-only storage, and approximately seven-day expiry;
- session preservation on issue, replacement, and cancellation;
- old-link invalidation on replacement and cancellation;
- one successful redemption with a new login and password, then 404 on reuse;
- the member's old session ending while another member's session and workspace session counts stay unchanged;
- stable member identity and role, reset pending cleared, and audit counts.

A separate named regression issues a real reset through the Owner route, suspends the member, and verifies the old token returns 404, the session ends, and no reset row remains. It then reactivates, verifies the old token still returns 404 while the existing credential signs in, issues a second reset, removes the member, and verifies the second token returns 404, the member session ends, and both recovery routes return 404. It also preserves the workspace account and session counts.

`acceptance/test_organization_server_browser.py` runs the configured `https://studio.example.test:<port>` origin through a local TLS reverse proxy with separate Owner and member browser contexts. It covers Owner issuance, member session preservation, Owner cancellation, reissue, member redemption with a hidden name field and new login, old-password refusal, new-password sign-in, refreshed roster, then the lifecycle suspend/reactivate/remove journey with the new credential.

Local results after the rebase:

- `python -m pytest acceptance/test_organization_server_access.py acceptance/test_organization_member_signin.py acceptance/test_organization_server_browser.py -q` — 21 passed in 32.60s.
- Named recovery and lifecycle selection — 7 passed in 16.66s.
- `npx tsc -p tsconfig.json` — exit 0.
- `python -m py_compile organization.py acceptance/test_organization_server_access.py acceptance/test_organization_server_browser.py` — exit 0.

The exact-head Acceptance CI run is the one full run for this change. No duplicate local full suite was run.

- Workflow: `Acceptance CI` run [47258954187](https://github.com/forkcommons/CuePorch/actions/runs/47258954187), job `144793328057`.
- Head: `bc93a59d51930767519fde976fde5ed330915fd7`.
- Result: passed in 30m8s; JUnit artifact `acceptance-results.xml` reports 514 tests, 0 failures, 0 errors, 6 skipped (1679.4s of test time).

## Scope limits

This slice adds no workspace DB write, workspace account or role change, workspace session change, file or content-right change, account-link change, email provider, external identity provider, new listener, federation, or real deployment. It does not expose `/desktop` routes or accept the desktop bearer on the server surface. No installer was built.

## Review and merge

Independent review is requested for the authority boundary, the separate reset/cancel/remove intents, session invalidation timing, and the browser journey. Do not self-merge.

At report time: PR #317 is `OPEN`, `MERGEABLE`, merge state `CLEAN` at head `bc93a59d51930767519fde976fde5ed330915fd7`, not merged. No independent review has been recorded in this session.
