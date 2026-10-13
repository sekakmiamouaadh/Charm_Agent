# Home Assistant phone authentication — 0.2.35 (36)

Verified on 12 October 2026 with local fixture accounts, servers and devices.

## Failure and recovery

Charm's setup endpoint returns HTTP 403 with `Mobile controller authentication
required.` when the account session, installation ID and controller secret do
not match a registered mobile session. This check runs before a Home Assistant
connection is created. It does not report a rejected Home Assistant access token.

A saved Keychain login can outlive the installation ID in UserDefaults. The
previous client restored that login without always registering the current
installation. The new client handles this exact setup rejection by fetching
CSRF, registering the current installation with its saved controller secret,
requiring HTTP 201, and retrying setup once. Registration 404 is not accepted as
recovery. Concurrent rejections share one repair, registration waits for access
refresh, and sign-out/account changes prevent stale retries. Poll, inventory,
settings and command requests do not use this replay path.

If recovery still fails, the app directs the user to sign out of Charm, sign in
again, and reconnect Home Assistant. The same workaround applies to older builds.

## Verification

All 32 native unit tests passed, including 14 account API tests and 16 Home
Assistant lifecycle tests. All seven distinct Home Assistant UI scenarios have
passing results. The full run passed 38 of 39 tests; its saved-server test
restored successfully but missed an offscreen reconfigure button. Recorded
video showed the tap scrolling that control into view without activating it.
The test now explicitly scrolls before tapping, retaining every assertion.
A focused rerun passed both the saved-server/reconfigure/disconnect scenario
and the authentication-recovery/command scenario. All 32 unit tests were also
rerun successfully after the final per-request account-change guard.

The rented Apple silicon Mac runs Xcode 27.0 (27A266a), macOS 26.7, and an iPhone
17 Pro simulator with iOS 27.0. Simulator signing remains enabled for Keychain.

The earlier 0.2.34 fixture bypassed Charm account authentication. The fixture
now signs in through `CharmAPI.login`, requires CSRF and a valid
session cookie, binds mobile registration to that exact session and installation,
and checks the controller header on each Home Assistant phone request. Existing
controller secrets must match; replacement secrets return 409. Fixture secrets
are dummy values, omitted from request logs. DEBUG credentials use an isolated
Keychain service only with the explicit fixture flag and exact loopback origin.
The fixture path is compiled out of Release builds.

The foreground-command UI check changes the installation ID after sign-in,
expects setup authentication results `[false, true]`, two registrations (initial
sign-in plus repair), one rejection, authenticated inventory/poll/receipts, and
exactly one targeted Home Assistant light service call.

Retained Mac evidence:

- `~/Charm/home-assistant-auth-final.xcresult` — 32 unit + seven UI tests,
  including the recorded interaction failure.
- `~/Charm/home-assistant-auth-guard-units.xcresult` — 32 passing unit tests
  with the final request guard.
- `~/Charm/home-assistant-auth-ui-rerun.xcresult` — both focused UI cases pass
  with the final request guard and corrected scroll interaction.

Matching logs and actual UI screenshots accompany the unsigned build artifact.
The previously observed frame-dimension runtime warning remains; this patch
does not change the Home screen layout code.

The fixture is a protocol check, not a deployment of Django or a live Home
Assistant server. The user's installed phone/session has not been inspected.
The simulator cannot verify the home network, real account permissions, iOS
Local Network permission, or physical device actions. API command acceptance
does not prove physical completion. Physical testing still requires a signed
iPhone build.
