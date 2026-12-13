# rmt_menu.py

An interactive, tree-aware product manager for SUSE **Repository Mirroring Tool (RMT)**.

`rmt-cli` works by product ID and shows no module hierarchy. `rmt_menu.py` reads the RMT's own database and shows each product's modules as a tree, the same layout `SUSEConnect -l` gives you. You pick the modules you want from that tree, and the script handles the parent/child rules for you. It can also clean up products you no longer need.

## Features

- **Add mode:** Product → Architecture → Version → module tree → enable, then mirror if you want.
  - Selecting a module automatically selects its parent chain.
  - Deselecting a module drops everything below it.
  - Markers show recommended modules, modules that need a registration code, and modules already mirrored.
- **Cleanup mode:** pick mirrored products to remove, then disable them and delete their files.
  - Finds child modules that would be left **orphaned** and asks separately whether to remove them too.
  - Takes each base product's tree into account. For example, Basesystem stays if SLED is still mirrored when you remove SLES.
  - Disables children before parents.
  - Afterwards, checks whether a product you meant to keep was disabled through a shared repository, and offers to re-enable it.
  - Runs `rmt-cli repos clean` and, optionally, `rmt-cli clean packages` (dry run first).
- **Only what this RMT offers:** it shows only products this RMT is entitled to, read live from its database. It shows only released products by default.
- **Nothing written to disk:** it reads the catalog once at startup and doesn't save any data or cache.
- **Menus:** full-screen curses menus, with plain numbered menus as a fallback.

## Requirements

- Run it **as root on the RMT server**. It needs local database access and `rmt-cli`.
- Python 3.6 or newer, standard library only.
  - SLES 15 SP6/SP7 ship Python 3.6.15.
  - SLES 16 ships Python 3.13.
- For the curses menus on SLES 15:

  ```
  zypper in python3-curses
  ```

  Without it, the script uses plain numbered menus.
- The `mariadb` (or `mysql`) client and `rmt-cli`, both of which come with RMT.

Minimum supported platform: **SLES 15 SP6**.

## Installation

```
curl -O https://https://github.com/josephoaks/SUSE/tree/main/RMT/rmt_menu.py      # or scp it to the RMT host
chmod +x rmt_menu.py
```

## Usage

```
./rmt_menu.py [--db NAME] [--release-stage STAGE] [--auto-mirror ask|yes|no] [--plain]
```

| Option | Environment variable | Default | Purpose |
|---|---|---|---|
| `--db` | `RMT_DB_NAME` | `rmt` | RMT database name |
| `--release-stage` | `RMT_RELEASE_STAGE` | `released` | Product stage to show (`beta` to see betas) |
| `--auto-mirror` | `RMT_AUTO_MIRROR` | `ask` | Run `rmt-cli mirror` after enabling |
| `--plain` | – | off | Force plain numbered menus |

On startup, if anything is already mirrored, the script asks whether you want to **Add** or **Clean up**. On an empty RMT, it goes straight to Add, and on the very first run it runs `rmt-cli sync`.

### Keys (curses menus)

| Key | Action |
|---|---|
| ↑ / ↓ (or `j` / `k`) | Move |
| PgUp / PgDn, Home / End | Jump |
| Space | Toggle the highlighted item |
| Enter | Select or finish |
| `q` | Back / cancel |
| `a` / `A` / `c` | Module tree: select recommended / select all / clear |

The arrow keys work whichever escape sequence your terminal sends (`ESC [ B` or `ESC O B`), including over SSH and inside tmux or screen.

In the plain menus, type comma-separated numbers to toggle items (e.g. `1,2,4`), then `d` when done or `q` to cancel.

## What it runs

Every change goes through `rmt-cli`, and the script asks you to confirm first:

| Step | Command |
|---|---|
| Enable | `rmt-cli products enable <ids…>` |
| Disable | `rmt-cli products disable <id>` (one per product, children first) |
| Delete files of repos no longer mirrored | `rmt-cli repos clean` (asks for its own confirmation) |
| Delete dangling files (optional) | `rmt-cli clean packages --dry-run`, then `rmt-cli clean packages` |
| Mirror (optional) | `rmt-cli mirror` |

Disabling a product does **not** free disk space. That only happens when `repos clean` runs.

## Notes and limitations

- The script reads RMT's internal tables (`products`, `products_extensions`) directly, because `rmt-cli` doesn't expose the module hierarchy. That schema isn't a public interface. At startup the script checks that every column it uses exists, and if any are missing it stops with a clear error instead of guessing.
- It reads mirror status from `rmt-cli products list --all --csv`.
- It manages SUSE products only. Custom repositories (`rmt-cli repos custom …`) aren't managed by this tool.

## Tested with

- Python 3.6 through 3.13 (a compatibility check, plus test runs against a mocked RMT)
- RMT on SLES 15 SP7 (`rmt-server` version: _fill in_)

## Author

Joseph Oaks. The original bash version is from November 2023; it was ported to Python in December 2026.

## License

_Choose one (e.g. MIT, GPL-3.0) before publishing._
