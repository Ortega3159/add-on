# Home Assistant Apps: Wealthfolio (Unofficial)

This repository is a Home Assistant app repository. It provides one app,
**Wealthfolio (Unofficial)**, which runs the self-hosted
[Wealthfolio](https://github.com/wealthfolio/wealthfolio) personal-finance
application inside Home Assistant.

## What this is, and what it is not

- **Wealthfolio** is an independent open-source project with its own
  maintainers, releases and documentation. Everything about what the
  application does belongs to that project.
- **This repository is an unofficial wrapper.** It is not affiliated with,
  endorsed by or supported by the Wealthfolio project. It builds the
  official upstream container image, pinned by digest, and adds only what
  Home Assistant needs: configuration options, a startup script that
  provides the master key, and an AppArmor profile.
- Problems with this wrapper (installation, configuration, updates, the
  startup script) belong in this repository. Problems with Wealthfolio
  itself belong upstream.

**Status: experimental.** The app is published with `stage: experimental`.
Expect rough edges, back up before every update, and do not treat it as a
substitute for your own backups of financial data.

## Install

Supported architectures: `amd64` and `aarch64`.

1. In Home Assistant, go to **Settings > Apps** and select **Install app**.
2. Open the menu in the top-right corner, select **Repositories**, enter
   `https://github.com/Ortega3159/add-on` and select **Add**.
3. Install **Wealthfolio (Unofficial)**, then follow the
   [application documentation](tracker/DOCS.md) to set the required options
   before the first start.

Home Assistant builds the image on your device from the files in
[`tracker/`](tracker/); no prebuilt container image is published.

## Documentation

For users of the app:

- [Application documentation](tracker/DOCS.md): setup, configuration
  reference, network access, MCP, storage and master key, backup and
  recovery, updates, troubleshooting.
- [Changelog](tracker/CHANGELOG.md).

For maintainers:

- [Updater](scripts/wealthfolio_updater/README.md): how upstream releases are
  discovered, validated and published to this repository.
- [Validation harness](scripts/ci/README.md): the container, migration,
  AppArmor and regression checks, and how to run them.

## How updates are validated

An automated workflow looks for new stable upstream releases. For a
candidate it resolves the exact upstream image digest, rebuilds the two
files that carry the upstream version (`tracker/Dockerfile` and
`tracker/config.yml`), and runs the validation harness on native `amd64`
and `arm64` runners: image build, authenticated data operations, restart
persistence, migration from the currently published version, and AppArmor
enforcement. Only a candidate that passes every check is committed. Nothing
is published when discovery, validation or the repository state is
inconclusive.

This is synthetic testing. It does not cover every possible user data
state, and it does not publish a release the moment upstream does. Details
and limits are in the [updater](scripts/wealthfolio_updater/README.md) and
[harness](scripts/ci/README.md) documentation.
