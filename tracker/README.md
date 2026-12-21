# Wealthfolio (Unofficial)

Runs the self-hosted [Wealthfolio](https://github.com/wealthfolio/wealthfolio)
personal-finance application on Home Assistant. Wealthfolio tracks accounts,
holdings, activities and performance in a local database and serves a web
interface.

**This is an unofficial wrapper.** It is not affiliated with or endorsed by
the Wealthfolio project. It runs the official upstream image, pinned by
digest, with a Home Assistant configuration layer around it.

- **Experimental.** Back up before every update.
- Architectures: `amd64` and `aarch64`.
- Web interface on port `8088` (plain HTTP; see the network section of the
  documentation).
- Login is always required. You provide a password hash in the app
  configuration.
- An optional MCP endpoint for AI clients is available and **disabled by
  default**.

Read the **Documentation** tab before the first start: two options must be
set, and the documentation explains the master key, backups and recovery.
