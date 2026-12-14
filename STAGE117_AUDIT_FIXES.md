# STAGE117 — Audit fixes

## Access control

- Added a server-side team-role guard for shared shop operations. Only the shop owner and `operator` may switch, disconnect, add, or re-authorize Playerok accounts.
- Hid account-management controls from read-only team members in `/accounts` and connection information screens. Direct callbacks and Mini App requests are also guarded.
- Read-only team members cannot change shared statistics visibility or the shop timezone.
- Restricted seller profile, wallet balance, and wallet transaction history endpoints to the owner and `operator` role. The role check runs before creating a Playerok API client.
- Redacted plan/subscription details and account-management metadata from the read-only team dashboard.
- `miniapp_diagnostics()` now requires `Feature.OPERATIONS_HEALTH` through `PermissionService.authorize()` rather than basic authentication only.
- Unknown team roles fail closed for shared shop mutations and financial account endpoints.

## Seller review synchronization

- Review-history sync now persists its continuation cursor after each successful page.
- When a bounded cycle reaches its page limit, it remains explicitly marked as partial and resumes from the saved cursor on the next cycle.
- A successful final page clears the cursor/partial flag and updates the completion timestamp.
- The continuation flag is stored in the per-connection settings bucket to preserve multi-account isolation. Legacy cursor values without the new partial marker are ignored.

## Regression coverage

Added `tests/test_stage116_audit_fixes.py` for team-role restrictions, wallet data access, dashboard redaction, diagnostics entitlement, and multi-cycle review pagination. Updated wallet service test doubles and per-connection settings assertions.

## Verification

- `python -m compileall -q bot core database modules playerok tests` — passed.
- Targeted regression suite across access control, Mini App, Playerok client/listener, connections, and data isolation — passed (see delivery summary).
- The complete `pytest -q` run did not finish within the 120-second execution limit; its output reached 26% before timeout. This is not reported as a full-suite pass.
