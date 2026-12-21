# Wealthfolio (Unofficial): documentation

This app runs the official [Wealthfolio](https://github.com/wealthfolio/wealthfolio)
container image inside Home Assistant. It is an **unofficial wrapper**: it is
not affiliated with or endorsed by the Wealthfolio project, and the stage is
**experimental**. What Wealthfolio itself does is described by the upstream
project; this page covers only what the wrapper adds and how to operate it.

Where it matters, statements are marked **tested** (checked by this
repository's validation) or **not tested**. Anything else follows from the
configuration or from Home Assistant's own documentation.

## Contents

- [Installation and first start](#installation-and-first-start)
- [Configuration reference](#configuration-reference)
- [Network access](#network-access)
- [MCP](#mcp)
- [REST API](#rest-api)
- [Persistent storage and the master key](#persistent-storage-and-the-master-key)
- [Backup and recovery](#backup-and-recovery)
- [Updates and compatibility](#updates-and-compatibility)
- [Troubleshooting](#troubleshooting)

## Installation and first start

1. In Home Assistant open **Settings > Apps** and select **Install app**.
2. In the top-right menu select **Repositories**, enter
   `https://github.com/Ortega3159/add-on` and select **Add**.
3. Install **Wealthfolio (Unofficial)**. Home Assistant builds the image on
   your device, so the first installation takes a while and needs Internet
   access.
4. Before starting, open the **Configuration** tab and set
   `auth_password_hash` and `cors_allow_origins` (see below). The app does not
   start without them.
5. Start the app and open the web interface (**Open web UI**, or port `8088`
   on your Home Assistant host). Sign in with the password you hashed.

### Create the password hash

`auth_password_hash` is **not** your password. It is an Argon2id hash of it, in
PHC format (it starts with `$argon2id$`). The wrapper never stores or sees the
plain password, and login is always required: there is no setting that turns
authentication off.

Create the hash on a trusted computer, not on Home Assistant. You need Docker
and a **Bash or Zsh** shell (Linux or macOS terminal, or WSL on Windows). The
password is typed at a hidden prompt and passed to the tool on standard input,
so it never appears in a command line, the process list or shell history, and
no file is written.

In **Bash**:

```bash
read -r -s -p 'Password: ' PW; echo
printf '%s' "$PW" | docker run --rm -i alpine:3 sh -c 'apk add -q --no-cache argon2 >/dev/null && argon2 "$(head -c 12 /dev/urandom | base64 | tr -d "+/=\n")" -id -e'
unset PW
```

In **Zsh** (`read -p` means something else there), use this first line instead
and keep the other two:

```bash
read -r -s 'PW?Password: '; echo
```

The last line printed is the hash, starting with `$argon2id$` (the line above it
is empty). Paste it
into `auth_password_hash` exactly, without quotes or spaces. If you already
have the `argon2` command-line tool, `argon2 <salt> -id -e` with the password
on standard input produces the same format; do not pass the password as an
argument. Avoid online generators for real passwords.

A hash made this way was **tested** with the app image (right password signs
in, wrong password is rejected). An invalid hash stops the app at startup with
an error naming `WF_AUTH_PASSWORD_HASH`. Never put a real password or hash in an
issue or log excerpt.

## Configuration reference

Set options in the app's **Configuration** tab. Home Assistant validates them
against the schema before saving. **Any change takes effect only after the
app is restarted.**

| Option | Type | Default | Required |
|---|---|---|---|
| `auth_password_hash` | password (string) | none | yes |
| `cors_allow_origins` | non-empty string | none | yes |
| `auth_token_ttl_minutes` | integer, 1 or more | `480` | no |
| `mcp_enabled` | boolean | `false` | no |

### `auth_password_hash`

The Argon2id PHC hash of the password used to sign in to the web interface.
Required; the app refuses to start without it. Home Assistant masks the field.
See [Create the password hash](#create-the-password-hash). To change the
password, generate a new hash, replace the option and restart.

### `cors_allow_origins`

A comma-separated list of browser origins, for example
`http://homeassistant.local:8088`. An origin is scheme, host and port, with
no path. Required and non-empty. The wrapper rejects any value containing
`*`, so you cannot allow every origin.

What it is: **Cross-Origin Resource Sharing** is a browser mechanism. It tells
a browser which *other* web origins may read responses from this server. What
it is not: it is **not authentication**, **not a firewall** and not an
access-control list for the network. Programs that are not browsers (`curl`,
scripts, native clients such as AI tools) ignore it entirely and are
controlled only by authentication.

The Wealthfolio web interface served by this app is same-origin with the
server, so its own address does **not** need to be listed (**tested** in a
browser: the interface loads and same-origin requests succeed when only a
different origin is configured). The option matters only for web pages served
from *another* origin, and the wrapper requires it to be set regardless. A page
from an origin that is not listed was blocked by the browser. Even for a listed
origin, a cross-origin JSON `POST` such as the login request was blocked by the
browser in the same test, because the server's reply to the browser's preflight
check carries no allowed methods or headers. This is upstream behavior; do not
rely on this option to make a separate web page work.

### `auth_token_ttl_minutes`

How long, in minutes, a web login token stays valid before you have to sign
in again (the lifetime is enforced by Wealthfolio). Integer of 1 or more; default `480` (eight hours). Shorter values
reduce the exposure of a stolen token; longer values mean fewer logins.

### `mcp_enabled`

Enables Wealthfolio's MCP endpoint. Boolean, default `false`. Only a real
boolean `true` enables it. If the stored value is somehow not a boolean (for
example after editing the stored options by hand), the app logs a warning
that does not print the value and keeps MCP **disabled**. See [MCP](#mcp).

Nothing else of Wealthfolio's environment is exposed as a supported option.
Upstream settings not listed here are fixed or left at upstream defaults by the
wrapper.

## Network access

The app listens on port `8088` inside the container, published on the host as
`8088/tcp`. The Home Assistant app configuration lets you change the host port;
if you do, `cors_allow_origins`
must use the port you browse to.

**The app serves plain HTTP and does not terminate TLS.** Anything sent to it,
including your password and any MCP access token, travels unencrypted unless
something else encrypts it. Choose consciously:

- **Local HTTP.** Fine for a trusted wired or isolated network that you
  control. Not a good idea on shared or untrusted networks, and a private
  address does **not** by itself mean the traffic is encrypted.
- **Encrypted VPN.** Reach your Home Assistant host through a VPN you operate
  (for example WireGuard or a mesh VPN). The VPN encrypts the path; the app
  still speaks HTTP inside it. Check that your VPN really encrypts the
  connection you use.
- **HTTPS through a reverse proxy or similar infrastructure.** You set this up
  and maintain it independently, for example `https://wealthfolio.example.com`
  forwarding to port `8088`. The wrapper provides no proxy, certificates or
  HTTPS option. If you do this, add the HTTPS origin to
  `cors_allow_origins`. The upstream server logs `cookie secure policy: auto`
  (upstream behavior): its session cookie is marked `Secure` only when the proxy
  sends `X-Forwarded-Proto: https`, so configure the proxy to send it.

Recommendation, not a requirement: use encrypted transport whenever you send
credentials or MCP tokens, and always outside a network you fully trust.

## MCP

[MCP](https://modelcontextprotocol.io) (Model Context Protocol) lets AI
clients talk to Wealthfolio. It is an optional upstream feature that this app
only switches on or off.

- **Disabled by default.** The `/mcp` route does not exist.
- **Enable it** by setting `mcp_enabled` to `true`, saving and **restarting the
  app**. The startup log says `MCP endpoint: enabled.` or
  `MCP endpoint: disabled.`.
- **Endpoint:** `/mcp` on the same host and port as the web interface, for
  example `http://homeassistant.local:8088/mcp`. There is no extra listener,
  port or service.
- **Authentication is separate from the web login.** The endpoint accepts only
  a Wealthfolio personal access token sent as a bearer token. A web login
  session does not work: with MCP enabled, a request without a token, or with
  only a session cookie, gets `401`.
- **Tokens are managed inside Wealthfolio**, not by the wrapper. In
  Wealthfolio's settings, open **AI agent access** (subtitle "MCP server and
  agent tokens"). There you create a token (**Create token**: name, scopes and
  an expiry from 7 days to no expiry), copy it once, because it is shown only at
  creation, and remove it with **Remove** when it is no longer needed. This
  wording comes from the upstream interface text; check it against your
  Wealthfolio version. The page may tell you to set `WF_MCP_ENABLED` and restart
  the server: in this app, use the `mcp_enabled` option instead. The wrapper does
  not change token scopes, auditing or any other upstream MCP behavior.
- **Disabling MCP does not revoke tokens.** It only stops the endpoint from
  answering. A token that has not been removed and has not expired works again
  when MCP is re-enabled (**tested**). To end a token's validity, remove it in
  Wealthfolio; upstream rejects removed and expired tokens. There is no token
  rotation: remove and recreate.
- **Treat a token like a password.** Prefer encrypted transport when sending
  it (see [Network access](#network-access)).

The wrapper does not add MCP-specific host filtering, auditing switches or
network settings.

## REST API

Wealthfolio's web interface talks to the server over its REST API on the same
port. Notes for this wrapper:

- Authentication is required for the REST API in every configuration.
- MCP is optional and independent: **disabling MCP does not disable the REST
  API**, and the wrapper has no separate switch for the REST API.
- The REST API is an upstream interface, not a documented public contract of
  this wrapper, and it can change between upstream versions.

## Persistent storage and the master key

Everything lives under the app's `/data` volume, which Home Assistant keeps
across restarts and updates and includes in app backups:

| Path | Content |
|---|---|
| `/data/wealthfolio/` | Wealthfolio data directory (upstream 3.14.0 layout; it may change between upstream versions) |
| `/data/wealthfolio/profiles/<id>/app.db` | The database of a profile, with its `-wal` and `-shm` files while running |
| `/data/wealthfolio/secrets.json` | Stored secrets, encrypted with the master key |
| `/data/.wf_secret_key` | The master key |
| `/data/options.json` | Your configuration, written by Home Assistant |

**The master key** is 32 random bytes generated on the first start. Wealthfolio
uses it to encrypt sensitive stored data (for example saved provider
credentials); which data is covered is upstream behavior. The database and the
key belong together: data encrypted with one key cannot be read with another.
That is why the wrapper:

- keeps the key across restarts and updates and **never regenerates or
  modifies an existing key** (checked on every start);
- **refuses to start** if Wealthfolio data exists but the key is missing,
  instead of creating a new key that would make the existing data unreadable
  (**tested**);
- rejects an empty key, a symbolic link or a non-file at the key path;
- stores the key as `root`, mode `0600`.

**Durability.** Starting with wrapper revision `3.14.0-2`, a newly generated
key is flushed to storage (`fsync`) before it gets its final name, and the
directory entry is flushed after the rename. On every later start the existing
key file and the directory are flushed again before Wealthfolio starts. This
reduces the chance that a power loss or crash leaves encrypted data without its
key. It is not a guarantee: `fsync` asks the operating system and storage to
persist data, and a failing disk, a filesystem or controller that misreports
completion, or hardware failure can still lose it. The checks of this behavior
inject controlled errors; they are **not** power-loss tests.

**If flushing fails** the app stops before Wealthfolio starts and logs
`Unable to synchronize ...` naming the step (temporary key, stored key or key
directory):

- A failure before the key is installed leaves no key and removes only the
  temporary file. Restart to try again.
- A failure after the key is installed, or for an existing key, **keeps the key
  exactly as it is**. A restart retries, reuses the same key and re-runs the
  flush (**tested**).

**Do not delete or regenerate `/data/.wf_secret_key` to fix a startup error**,
and do not clear the data folder because it looks empty. Losing or replacing
the key can make encrypted data permanently unreadable. Fix the cause (storage
full, read-only or failing storage) and restart, or restore from a backup.

## Backup and recovery

The app is configured with `backup: cold`. In a test on Home Assistant OS, a
backup stopped the app, copied its data and started it again within a few
seconds (small synthetic data; larger databases take longer, and the app is
unavailable meanwhile). The Supervisor logs the stop as exit code `143` (see
[Troubleshooting](#troubleshooting)) and the app may briefly show an error state.

The database and the master key are both under `/data`, so a backup that
includes this app contains both together. That pairing is what makes a restore
usable. It also means **a backup is as sensitive as the app itself**: whoever can
read an unencrypted backup has your data and the key to read it. Use Home
Assistant's backup encryption and keep copies in a safe place away from the
device (and keep the encryption key; without it the backup cannot be restored).

- **Include the app in your backups** and back up before every update,
  especially a new upstream version. A full Home Assistant backup also contains
  the app's image and, for a local app, the local app folder.
- **Restore through Home Assistant** (the Backups page of the system settings). Restoring
  only this app brings back its data, key, options and (for a local app) its
  image. Whether the app's *source folder* comes back depends on what you
  select: it is a separate item (`addons/local`) that has to be included when the
  app was removed from the device.
- **A copy of only the database file is not enough** to recover encrypted
  data: it needs the matching key. Keep them together.
- **Do not hand-edit** `/data` while the app is running.
- After an unexpected stop or a failed update, read the app log first. Recovery
  starts with restoring a consistent backup, not with deleting anything.

What has and has not been verified:

| Behavior | Status |
|---|---|
| Data, secret and key survive restarts and the `3.14.0-1` to `3.14.0-2` update | **Tested** (synthetic data; automated and on Home Assistant OS in a laboratory) |
| Missing key with existing data: startup refuses, no replacement key is made; restoring the same key makes the data readable again | **Tested** (synthetic data, Home Assistant OS laboratory) |
| Key flush failures keep the installed key and are retried at the next start | **Tested** (controlled fault injection, container level) |
| Full Home Assistant backup: app stopped, backed up, started again and working | **Tested** (Home Assistant OS laboratory, `amd64`, synthetic data) |
| Restore of this app from that backup after its data was damaged, and again after it was uninstalled and its source folder removed: database, options (including `mcp_enabled`), master key, encrypted secret and an MCP token all came back and worked | **Tested** (same laboratory; restore of the app, not of the whole system) |
| Restoring onto a different, freshly installed Home Assistant host; restoring Home Assistant Core and other apps; `aarch64` on Home Assistant OS; large databases | **Not tested** |
| Downgrading to an older version | **Not tested**; restore a backup instead of downgrading |

## Updates and compatibility

**Version format.** `<upstream version>-<wrapper revision>`, for example
`3.14.0-2`: Wealthfolio `3.14.0`, second wrapper revision. A new wrapper
revision means the wrapper changed (options, startup script, profile); a new
upstream version resets the revision to `1`. A documentation-only change does
not change the version. See the [changelog](CHANGELOG.md).

**Pinned upstream image.** The wrapper's Dockerfile pins the upstream image by
version **and digest**, so the app you build is the upstream release that was
validated, not whatever a tag points to today. Home Assistant builds the image
locally, and operating-system packages installed during that build can still
differ between builds.

**Validation before publication.** An automated workflow tests an update
candidate before it is committed: image build, sign-in and data operations,
restart persistence, migration from the currently published version, and
AppArmor enforcement, on native `amd64` and `arm64`. See the
[maintainer documentation](../scripts/wealthfolio_updater/README.md).

**Limits.** The migration test uses synthetic data written by the previously
published version. It does not cover every historical data state, skipped
versions, a long-lived real database, other integrations or the Home Assistant
Supervisor update path for each release. Upstream releases are not published
the moment they appear: an update waits for the scheduled check and for every
validation to pass, and nothing is published when a check fails or is
inconclusive.

**Before a consequential update**, make a backup that includes this app.

## Troubleshooting

Read the app log first (**Log** tab). Log lines from the wrapper start with
`[wealthfolio]`.

| Symptom | Likely cause and action |
|---|---|
| `ERROR: auth_password_hash is required.` or `cors_allow_origins is required.` | The option is empty. Set it in **Configuration** and restart. |
| `cors_allow_origins cannot contain the wildcard '*'.` | List explicit origins, comma separated. |
| `auth_token_ttl_minutes must be a positive integer.` | Use a whole number of 1 or more. |
| Start fails and the log names `WF_AUTH_PASSWORD_HASH` | The value is not a valid Argon2id PHC hash (it must start with `$argon2id$`). Generate it again as described above. |
| Cannot sign in | Use the password you hashed, not the hash. Check that the hash was pasted completely, then restart after changing it. A login also expires after `auth_token_ttl_minutes`. |
| The browser reports a CORS error | The page's origin (scheme, host, port) is not in `cors_allow_origins`. Add exactly what is in the address bar. CORS does not affect `curl` or native clients. |
| `/mcp` returns `404` or `405` | MCP is disabled. Set `mcp_enabled` to `true` and restart. |
| `/mcp` returns `401` | Send a valid personal access token as a bearer token. A web login session is not accepted, and a removed or expired token is rejected. |
| `Existing Wealthfolio data was found but the master key is missing` | Do not start over. Restore the app from a backup that contains `/data/.wf_secret_key`. The wrapper will not create a replacement key. |
| `The stored Wealthfolio master key is empty` | The key file is damaged. Restore it from a backup; do not delete data. |
| `... must not be a symbolic link` or `... is not a regular file` | The key path was changed by hand. Restore the original file from a backup. |
| `Unable to synchronize ...` | Storage did not confirm the flush. Check free space and the health of the storage, then restart; the key is kept and retried. See [Persistent storage and the master key](#persistent-storage-and-the-master-key). |
| Permission or `Operation not permitted` errors on `/data` | Look for AppArmor denials in the host and Supervisor logs. Do not disable the profile. Report the exact denied path and operation as an issue. |

**Exit status 143.** When Home Assistant stops the app (including for a cold
backup), the app's main process typically ends with status `143`, which is
`128 + SIGTERM`. The Supervisor logs a warning that the app "did not handle SIGTERM" and may
show the app in an error state after a normal stop (**observed**); the app is
stopped and starts again normally. The validation reports the status
informationally. It means the process ended on the stop signal. It
is **not** a statement that Wealthfolio shuts down gracefully, which this
wrapper has not verified; a stop status has to be read together with the
actual log and what you were doing. Protection of the database across an abrupt stop
depends on upstream's use of SQLite; that was not tested here.
