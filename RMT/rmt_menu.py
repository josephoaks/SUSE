#!/usr/bin/env python3
"""
rmt_menu.py -- interactive, tree-aware product manager for SUSE RMT.

Written by: Joseph Oaks (original bash version 15 Nov 2023; Python port Dec 2026)

Discovers everything live from the RMT's own database, so it only offers the
products THIS RMT is entitled to.

Modes (asked at startup when anything is already mirrored):
  Add      : Product -> Architecture -> Version -> Module tree -> enable (+ mirror)
  Clean up : pick mirrored products -> cascade to orphaned children ->
             `rmt-cli products disable` -> `rmt-cli repos clean`
             -> optional `rmt-cli clean packages`

Key properties:
  * Reads the RMT MariaDB ONCE at startup and holds it in memory; persists nothing.
  * Enables/disables by numeric product ID (unambiguous).
  * Selecting a module pulls in its parent chain; deselecting drops its children.
  * Only released products by default (no betas), only bases that have a tree.
  * Standard library only. Targets Python 3.6+: SLES 15 SP6/SP7 ship 3.6.15; SLES 16 ships 3.13.
  * Uses curses menus when available (SLES 15: `python3-curses` package),
    otherwise falls back to plain numbered menus. Force plain with --plain.

Must run as root on the RMT server (needs local DB access + rmt-cli).
"""

import argparse
import csv
import io
import os
import re
import shutil
import subprocess
import sys

os.environ.setdefault("ESCDELAY", "25")   # snappy arrow keys; must precede initscr
try:
    import curses
    HAVE_CURSES = True
except ImportError:  # SLES 15: zypper in python3-curses
    HAVE_CURSES = False


###############################################################################
# Output helpers (used outside curses screens)
###############################################################################
_TTY = sys.stdout.isatty()


def _c(code):
    return code if _TTY else ""


RESET, BOLD, DIM = _c("\033[0m"), _c("\033[1m"), _c("\033[0;90m")
BLUE, GREEN, YEL, RED, CYAN = (_c("\033[1;34m"), _c("\033[1;32m"), _c("\033[1;33m"),
                               _c("\033[1;31m"), _c("\033[1;36m"))


def info(msg):
    print("{}==>{} {}".format(BLUE, RESET, msg))


def ok(msg):
    print("{}[OK]{} {}".format(GREEN, RESET, msg))


def warn(msg):
    print("{}[!]{} {}".format(YEL, RESET, msg), file=sys.stderr)


def die(msg):
    print("{}[x]{} {}".format(RED, RESET, msg), file=sys.stderr)
    sys.exit(1)


def hr():
    print("{}{}{}".format(DIM, "-" * 62, RESET))


def natural_key(s):
    """'15-SP10' sorts after '15-SP7'."""
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s or "")]


###############################################################################
# RMT access: database (read-only) + rmt-cli
###############################################################################
class Rmt(object):
    def __init__(self, db_name):
        self.db_name = db_name
        self.mysql = shutil.which("mariadb") or shutil.which("mysql")
        self.cli = shutil.which("rmt-cli")

    def query(self, sql):
        """Run SQL, return list of rows (lists of str). Tab-separated batch mode."""
        p = subprocess.run([self.mysql, self.db_name, "-N", "--batch", "-e", sql],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           universal_newlines=True)
        if p.returncode != 0:
            raise RuntimeError(p.stderr.strip() or "query failed")
        return [line.split("\t") for line in p.stdout.splitlines() if line]

    def cli_run(self, *args):
        """Run rmt-cli attached to the terminal (user sees its output/prompts)."""
        return subprocess.call([self.cli] + list(args)) == 0

    def cli_capture(self, *args):
        p = subprocess.run([self.cli] + list(args), stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, universal_newlines=True)
        return p.stdout if p.returncode == 0 else ""

    def preflight(self):
        if os.geteuid() != 0:
            warn("Not running as root; DB access may fail.")
        if not self.mysql:
            die("No 'mariadb'/'mysql' client found.")
        if not self.cli:
            die("'rmt-cli' not found -- run this on the RMT server.")
        try:
            self.query("SELECT 1;")
        except RuntimeError:
            die("Cannot query database '{}'. Run as root on the RMT (or use --db).".format(self.db_name))
        # Schema guard: this tool reads RMT's internal tables directly.
        needed = {"products": {"id", "identifier", "name", "version", "arch", "free",
                               "product_type", "release_stage"},
                  "products_extensions": {"product_id", "extension_id",
                                          "root_product_id", "recommended"}}
        rows = self.query(
            "SELECT table_name, column_name FROM information_schema.columns "
            "WHERE table_schema='{}' AND table_name IN ('products','products_extensions');"
            .format(self.db_name.replace("'", "")))
        have = {}
        for t, c in rows:
            have.setdefault(t, set()).add(c)
        missing = ["{}.{}".format(t, c) for t, cols in needed.items()
                   for c in sorted(cols - have.get(t, set()))]
        if missing:
            die("RMT schema differs from what this tool expects (missing: {}).\n"
                "    Your RMT version may have changed its database layout."
                .format(", ".join(missing)))
        if self.query("SELECT COUNT(*) FROM products;")[0][0] == "0":
            info("First run detected; syncing product catalog with SCC...")
            if not self.cli_run("sync"):
                die("rmt-cli sync failed -- check /etc/rmt.conf credentials and retry.")
            ok("Sync complete.")


###############################################################################
# In-memory catalog
###############################################################################
class Product(object):
    __slots__ = ("id", "ident", "name", "ver", "arch", "free", "ptype", "stage")

    def __init__(self, row):
        (self.id, self.ident, self.name, self.ver, self.arch,
         free, self.ptype, self.stage) = row
        self.free = free != "0"

    @property
    def pstr(self):
        return "/".join(x for x in (self.ident, self.ver, self.arch) if x)


class Catalog(object):
    def __init__(self, rmt, stage):
        self.rmt = rmt
        self.stage = stage
        self.products = {}
        self.edges = []            # (root, parent, child, recommended)
        self.g_children = {}       # parent -> set(child), across all roots
        self.g_parents = {}        # child  -> set(parent)
        self.root_parent = {}      # (root, child) -> parent within that root's tree
        self.mirrored = set()

    def load(self):
        info("Reading product catalog from RMT database (one-time)...")
        for row in self.rmt.query(
                "SELECT id, identifier, name, version, COALESCE(arch,''), COALESCE(free,1), "
                "COALESCE(product_type,''), COALESCE(release_stage,'') FROM products;"):
            p = Product(row)
            self.products[p.id] = p
        for root, parent, child, rec in self.rmt.query(
                "SELECT root_product_id, product_id, extension_id, COALESCE(recommended,0) "
                "FROM products_extensions;"):
            self.edges.append((root, parent, child, rec == "1"))
            self.g_children.setdefault(parent, set()).add(child)
            self.g_parents.setdefault(child, set()).add(parent)
            self.root_parent[(root, child)] = parent
        ok("Loaded {} products.".format(len(self.products)))
        self.refresh_mirrored()

    def refresh_mirrored(self):
        """rmt-cli is authoritative for what is mirrored. Parsed with csv so
        product names containing commas don't break the columns."""
        out = self.rmt.cli_capture("products", "list", "--all", "--csv")
        self.mirrored = set()
        reader = csv.reader(io.StringIO(out))
        header = next(reader, None)
        if not header:
            return
        try:
            id_col = header.index("ID")
            m_col = next(i for i, h in enumerate(header) if h.lower().startswith("mirror"))
        except (ValueError, StopIteration):
            warn("Unexpected 'rmt-cli products list --csv' header: {}".format(header))
            return
        for row in reader:
            if len(row) > max(id_col, m_col) and row[m_col].strip().lower() == "true":
                self.mirrored.add(row[id_col].strip())

    # ---- Add-mode menu data (all in memory) ----
    def _bases(self):
        roots = {e[0] for e in self.edges}
        return [p for pid, p in self.products.items()
                if pid in roots and p.ptype == "base" and p.stage == self.stage and p.arch]

    def base_names(self):
        return sorted({p.name for p in self._bases()}, key=natural_key)

    def arches_for(self, name):
        return sorted({p.arch for p in self._bases() if p.name == name})

    def versions_for(self, name, arch):
        return sorted(((p.ver, p.id) for p in self._bases()
                       if p.name == name and p.arch == arch),
                      key=lambda t: natural_key(t[0]))

    def tree_for(self, root):
        return Tree(self, root)


###############################################################################
# Module tree for one root (mirrors `SUSEConnect -l`)
###############################################################################
class Tree(object):
    def __init__(self, cat, root):
        self.cat = cat
        self.root = root
        self.children = {}
        self.parent = {}
        self.rec = {}
        for r, parent, child, rec in sorted(cat.edges, key=lambda e: (int(e[1]), int(e[2]))):
            if r != root:
                continue
            ext = cat.products.get(child)
            if not ext or ext.stage != cat.stage:
                continue
            self.children.setdefault(parent, []).append(child)
            self.parent[child] = parent
            self.rec[child] = rec
        self.selected = {root}

    def rows(self):
        """DFS order: list of (id, depth)."""
        out = []

        def walk(node, depth):
            for c in self.children.get(node, []):
                out.append((c, depth))
                walk(c, depth + 1)
        walk(self.root, 0)
        return out

    def toggle(self, node):
        if node in self.selected:
            self._deselect(node)
        else:
            self._select(node)

    def _select(self, node):
        while node and node != self.root:
            self.selected.add(node)
            node = self.parent.get(node)

    def _deselect(self, node):
        self.selected.discard(node)
        for c in self.children.get(node, []):
            if c in self.selected:
                self._deselect(c)

    def select_recommended(self):
        for c, r in self.rec.items():
            if r:
                self._select(c)

    def select_all(self):
        self.selected |= set(self.parent)

    def clear(self):
        self.selected = {self.root}


###############################################################################
# UI layer: curses or plain. Both expose the same three calls.
#   menu(title, options)                       -> index or None
#   checklist(title, subtitle, get_rows, toggle, extra_keys) -> True(done)/False(cancel)
#       get_rows() -> list of (text, checked, tags)  tags: subset of
#                     {"rec","reg","mirrored","base","auto"}
#       extra_keys: {"a": ("select recommended", fn), ...}
#   confirm(question, default) -> bool       (always plain; used between screens)
###############################################################################
TAG_TEXT = {"rec": "(recommended)", "reg": "$regcode", "mirrored": "(mirrored)",
            "base": "[base]"}


def confirm(question, default=False):
    suffix = " [Y/n] " if default else " [y/N] "
    try:
        ans = input(question + suffix).strip()
    except EOFError:
        return default
    return default if not ans else ans.lower().startswith("y")



class PlainUI(object):
    def menu(self, title, options):
        hr()
        info(title)
        hr()
        for i, o in enumerate(options, 1):
            print("  {:2d}) {}".format(i, o))
        print("  {:2d}) {}".format(len(options) + 1, "Back / Exit"))
        while True:
            n = input("Selection: ").strip()
            if n.isdigit():
                n = int(n)
                if 1 <= n <= len(options):
                    return n - 1
                if n == len(options) + 1:
                    return None
            warn("Invalid selection.")

    def checklist(self, title, subtitle, get_rows, toggle, extra_keys=None):
        extra_keys = extra_keys or {}
        colors = {"rec": CYAN, "reg": YEL, "mirrored": DIM, "base": BOLD}
        while True:
            hr()
            print(BOLD + title + RESET)
            if subtitle:
                print(DIM + subtitle + RESET)
            hr()
            print("Toggle items with comma-separated numbers (e.g. 1,2,4,11).")
            rows = get_rows()
            for i, (text, checked, tags) in enumerate(rows, 1):
                mark = GREEN + "[x]" + RESET if checked else "[ ]"
                flags = "".join(" " + colors.get(t, "") + TAG_TEXT[t] + RESET
                                for t in tags if t in TAG_TEXT)
                print("  {:2d}) {} {}{}".format(i, mark, text, flags))
            print()
            for k, (label, _) in extra_keys.items():
                print("  {}{}{}) {}".format(BOLD, k, RESET, label))
            print("  {}d{}) done    {}q{}) cancel".format(BOLD, RESET, BOLD, RESET))
            choice = input("Choice: ").strip()
            if choice == "d":
                return True
            if choice == "q":
                return False
            if choice in extra_keys:
                extra_keys[choice][1]()
                continue
            bad = []
            for tok in choice.split(","):
                tok = tok.strip()
                if not tok:
                    continue
                if tok.isdigit() and 1 <= int(tok) <= len(rows):
                    toggle(int(tok) - 1)
                else:
                    bad.append(tok)
            if bad:
                warn("Ignored invalid/out-of-range: {}".format(" ".join(bad)))


class CursesUI(object):
    """Each call opens and closes its own curses session, so rmt-cli output
    between screens prints normally to the terminal."""

    def _init(self, scr):
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        if curses.has_colors():
            curses.start_color()
            try:
                curses.use_default_colors()
                bg = -1
            except curses.error:
                bg = curses.COLOR_BLACK
            curses.init_pair(1, curses.COLOR_GREEN, bg)    # checked
            curses.init_pair(2, curses.COLOR_CYAN, bg)     # recommended
            curses.init_pair(3, curses.COLOR_YELLOW, bg)   # regcode
            curses.init_pair(4, curses.COLOR_BLUE, bg)     # title
        scr.keypad(True)

    @staticmethod
    def _cp(n):
        return curses.color_pair(n) if curses.has_colors() else 0

    def _put(self, scr, y, x, text, attr=0):
        h, w = scr.getmaxyx()
        if 0 <= y < h and x < w - 1:
            try:
                scr.addnstr(y, x, text, w - 1 - x, attr)
            except curses.error:
                pass

    # Escape sequences decoded by hand so arrows work whether the terminal sends
    # application-mode (ESC O B) or normal-mode (ESC [ B) cursor keys -- e.g.
    # over SSH, inside tmux/screen, or with a TERM that doesn't match.
    _SEQ = {"[A": "UP", "OA": "UP", "[B": "DOWN", "OB": "DOWN",
            "[5~": "PGUP", "[6~": "PGDN",
            "[H": "HOME", "OH": "HOME", "[1~": "HOME", "[7~": "HOME",
            "[F": "END", "OF": "END", "[4~": "END", "[8~": "END"}

    def _key(self, scr):
        """Return one of UP DOWN PGUP PGDN HOME END ENTER SPACE, a 1-char
        string, or None for anything unrecognised."""
        k = scr.getch()
        named = {curses.KEY_UP: "UP", curses.KEY_DOWN: "DOWN",
                 curses.KEY_PPAGE: "PGUP", curses.KEY_NPAGE: "PGDN",
                 curses.KEY_HOME: "HOME", curses.KEY_END: "END",
                 curses.KEY_ENTER: "ENTER", 10: "ENTER", 13: "ENTER", 32: "SPACE"}
        if k in named:
            return named[k]
        if k == 27:
            scr.timeout(50)
            seq = ""
            try:
                while len(seq) < 6:
                    c = scr.getch()
                    if c == -1:
                        break
                    seq += chr(c)
                    if seq in self._SEQ or (len(seq) > 1 and (chr(c).isalpha() or c == ord("~"))):
                        break
            finally:
                scr.timeout(-1)
            return self._SEQ.get(seq)       # bare ESC / unknown -> ignored
        if 0 < k < 256:
            return chr(k)
        return None

    def _scroll(self, cursor, top, view):
        if cursor < top:
            return cursor
        if cursor >= top + view:
            return cursor - view + 1
        return top

    def menu(self, title, options):
        opts = list(options) + ["Back / Exit"]

        def run(scr):
            self._init(scr)
            cur, top = 0, 0
            while True:
                scr.erase()
                h, _ = scr.getmaxyx()
                self._put(scr, 0, 1, title, curses.A_BOLD | self._cp(4))
                self._put(scr, 1, 1, "Up/Down (or j/k like in VIM) to move, Enter to select, q to go back",
                          curses.A_DIM)
                view = max(1, h - 4)
                top = self._scroll(cur, top, view)
                for i in range(top, min(len(opts), top + view)):
                    attr = curses.A_REVERSE if i == cur else 0
                    self._put(scr, 3 + i - top, 2, " {} ".format(opts[i]), attr)
                scr.refresh()
                k = self._key(scr)
                if k in ("UP", "k"):
                    cur = (cur - 1) % len(opts)
                elif k in ("DOWN", "j"):
                    cur = (cur + 1) % len(opts)
                elif k in ("HOME", "g", "PGUP"):
                    cur = 0
                elif k in ("END", "G", "PGDN"):
                    cur = len(opts) - 1
                elif k == "ENTER":
                    return None if cur == len(opts) - 1 else cur
                elif k == "q":
                    return None
        return curses.wrapper(run)

    def checklist(self, title, subtitle, get_rows, toggle, extra_keys=None):
        extra_keys = extra_keys or {}
        keyhelp = "  ".join("{}={}".format(k, v[0]) for k, v in extra_keys.items())

        def run(scr):
            self._init(scr)
            cur, top = 0, 0
            while True:
                rows = get_rows()
                scr.erase()
                h, _ = scr.getmaxyx()
                self._put(scr, 0, 1, title, curses.A_BOLD | self._cp(4))
                if subtitle:
                    self._put(scr, 1, 1, subtitle, curses.A_DIM)
                self._put(scr, 2, 1, "Up/Down=move  Space=toggle  Enter=done  q=cancel  " + keyhelp,
                          curses.A_DIM)
                view = max(1, h - 5)
                if rows:
                    cur = min(cur, len(rows) - 1)
                    top = self._scroll(cur, top, view)
                for i in range(top, min(len(rows), top + view)):
                    text, checked, tags = rows[i]
                    y = 4 + i - top
                    sel = curses.A_REVERSE if i == cur else 0
                    mark = "[x]" if checked else "[ ]"
                    self._put(scr, y, 2, mark, (self._cp(1) | curses.A_BOLD) if checked else 0)
                    self._put(scr, y, 6, text, sel)
                    x = 6 + len(text)
                    for t in tags:
                        if t not in TAG_TEXT:
                            continue
                        attr = {"rec": self._cp(2), "reg": self._cp(3),
                                "mirrored": curses.A_DIM, "base": curses.A_BOLD}[t]
                        self._put(scr, y, x + 1, TAG_TEXT[t], attr)
                        x += 1 + len(TAG_TEXT[t])
                if len(rows) > view:
                    self._put(scr, h - 1, 1, "{}/{}".format(cur + 1, len(rows)), curses.A_DIM)
                scr.refresh()
                k = self._key(scr)
                n = len(rows)
                if not n and k not in ("ENTER", "q"):
                    continue
                if k in ("UP", "k"):
                    cur = (cur - 1) % n
                elif k in ("DOWN", "j"):
                    cur = (cur + 1) % n
                elif k == "PGUP":
                    cur = max(0, cur - view)
                elif k == "PGDN":
                    cur = min(n - 1, cur + view)
                elif k in ("HOME", "g"):
                    cur = 0
                elif k in ("END", "G"):
                    cur = n - 1
                elif k == "SPACE":
                    toggle(cur)
                elif k == "ENTER":
                    return True
                elif k == "q":
                    return False
                elif k in extra_keys:
                    extra_keys[k][1]()
        return curses.wrapper(run)


###############################################################################
# ADD MODE
###############################################################################
def add_flow(ui, cat, rmt, auto_mirror):
    while True:
        names = cat.base_names()
        if not names:
            warn("No tree-bearing {} base products found in this RMT.".format(cat.stage))
            return
        i = ui.menu("Select a product (this RMT)", names)
        if i is None:
            return
        name = names[i]

        arches = cat.arches_for(name)
        i = ui.menu("Architecture for: {}".format(name), arches)
        if i is None:
            return
        arch = arches[i]

        versions = cat.versions_for(name, arch)
        i = ui.menu("Version for: {} {}".format(name, arch), [v for v, _ in versions])
        if i is None:
            return
        root = versions[i][1]

        tree = cat.tree_for(root)
        rp = cat.products[root]
        state = {"rows": tree.rows()}

        def get_rows():
            out = []
            for pid, depth in state["rows"]:
                p = cat.products[pid]
                tags = []
                if tree.rec.get(pid):
                    tags.append("rec")
                if not p.free:
                    tags.append("reg")
                if pid in cat.mirrored:
                    tags.append("mirrored")
                out.append(("    " * depth + p.name, pid in tree.selected, tags))
            return out

        done = ui.checklist(
            "{} {} {}".format(rp.name, rp.ver, rp.arch),
            "Base (always included): {}   Child selects parents; unselect drops children."
            .format(rp.pstr),
            get_rows,
            lambda idx: tree.toggle(state["rows"][idx][0]),
            {"a": ("recommended", tree.select_recommended),
             "A": ("ALL", tree.select_all),
             "c": ("clear", tree.clear)})
        if not done:
            warn("Cancelled this base; nothing enabled.")
        else:
            finalize_add(cat, rmt, tree, auto_mirror)
            cat.refresh_mirrored()
        if not confirm("Add another product?"):
            return


def finalize_add(cat, rmt, tree, auto_mirror):
    ids = [tree.root] + sorted((i for i in tree.selected if i != tree.root),
                               key=lambda x: cat.products[x].pstr)
    hr()
    info("Selected products to enable:")
    for pid in ids:
        p = cat.products[pid]
        reg = "" if p.free else " {}(needs regcode on client){}".format(YEL, RESET)
        print("   {}+{} {:46} {}{}".format(GREEN, RESET, p.pstr, p.name, reg))
    print("\n{}rmt-cli will be called with these product IDs:{}\n   {}".format(
        DIM, RESET, " ".join(ids)))
    hr()
    if not confirm("Enable these now?", default=True):
        warn("Skipped.")
        return
    info("Enabling...")
    if rmt.cli_run("products", "enable", *ids):
        ok("Products enabled.")
    else:
        warn("rmt-cli reported an error enabling one or more products.")

    do_mirror = auto_mirror == "yes" or (
        auto_mirror == "ask" and confirm("Run 'rmt-cli mirror' now? (can take a long time)"))
    if do_mirror:
        info("Mirroring (this may take a while)...")
        if not rmt.cli_run("mirror"):
            warn("Mirror reported errors -- review output.")
    else:
        warn("Skipped mirror. Run 'rmt-cli mirror' when ready.")


###############################################################################
# CLEANUP MODE
###############################################################################
def expand_removal(cat, picked):
    """Root-aware cascade. A mirrored module survives only if some mirrored base
    that is NOT being removed still reaches it through a parent chain with no
    removed links. Basesystem stays if SLED is still mirrored when you remove
    SLES; Server Applications (only under SLES) goes with SLES."""
    removal = set(picked)
    roots_of = {}
    for (root, child) in cat.root_parent:
        roots_of.setdefault(child, set()).add(root)

    def reachable(root, node):
        seen = set()
        while node != root:
            if node in removal or node in seen:
                return False
            seen.add(node)
            node = cat.root_parent.get((root, node))
            if node is None:
                return False
        return True

    changed = True
    while changed:
        changed = False
        for m in cat.mirrored:
            if m in removal or m not in roots_of:
                continue        # bases / tree-less products go only if picked
            if any(r in cat.mirrored and r not in removal and reachable(r, m)
                   for r in roots_of[m]):
                continue
            removal.add(m)
            changed = True
    return removal


def children_first(cat, ids):
    """Order so children are disabled before their parents."""
    remaining, order = set(ids), []
    while remaining:
        leaves = sorted(i for i in remaining
                        if not (cat.g_children.get(i, set()) & remaining))
        if not leaves:          # cycle guard -- shouldn't happen
            order.extend(sorted(remaining))
            break
        order.extend(leaves)
        remaining -= set(leaves)
    return order


def cleanup_flow(ui, cat, rmt):
    m_ids = sorted(cat.mirrored & set(cat.products),
                   key=lambda i: (cat.products[i].ptype != "base",
                                  natural_key(cat.products[i].pstr)))
    if not m_ids:
        warn("Nothing is currently mirrored.")
        return
    picked = set()

    def get_rows():
        rows = []
        for pid in m_ids:
            p = cat.products[pid]
            tags = ["base"] if p.ptype == "base" else []
            rows.append(("{:46} {}".format(p.pstr, p.name), pid in picked, tags))
        return rows

    def toggle(idx):
        picked.symmetric_difference_update({m_ids[idx]})

    if not ui.checklist("Currently mirrored products -- mark the ones to REMOVE",
                        "Children left with no other mirrored parent are removed with them.",
                        get_rows, toggle):
        return
    if not picked:
        warn("Nothing selected.")
        return

    orphans = expand_removal(cat, picked) - picked

    def show(title, ids, color, note=""):
        hr()
        info(title)
        for pid in children_first(cat, ids):
            p = cat.products[pid]
            print("   {}-{} {:46} {}{}".format(color, RESET, p.pstr, p.name, note))

    show("Products you selected to DISABLE:", picked, RED)
    full = set(picked)
    if orphans:
        show("These would be left orphaned (their parent is being removed and "
             "nothing else mirrored needs them):", orphans, YEL)
        hr()
        if confirm("Do you want to disable and clean up these {} orphan(s) too?"
                   .format(len(orphans))):
            full |= orphans
        else:
            warn("Orphans stay enabled and keep mirroring (and using disk).")
    hr()
    order = children_first(cat, full)
    if not confirm("Disable {} product(s) now?".format(len(order))):
        warn("Skipped; nothing changed.")
        return

    keep_before = cat.mirrored - full
    fails = 0
    for pid in order:
        info("Disabling {} (id {})...".format(cat.products[pid].pstr, pid))
        if not rmt.cli_run("products", "disable", pid):
            warn("Disable failed for id {}".format(pid))
            fails += 1
    if fails:
        warn("{} product(s) failed to disable.".format(fails))
    else:
        ok("Products disabled.")

    # Collateral check: shared repos can take down products you meant to keep.
    cat.refresh_mirrored()
    lost = sorted(keep_before - cat.mirrored)
    if lost:
        warn("These products you did NOT remove now show as not mirrored (shared repos?):")
        for pid in lost:
            print("     {}  {}".format(cat.products[pid].pstr, cat.products[pid].name),
                  file=sys.stderr)
        if confirm("Re-enable them before cleaning files?", default=True):
            if not rmt.cli_run("products", "enable", *lost):
                warn("Re-enable reported errors.")
            cat.refresh_mirrored()
        else:
            warn("Leaving them disabled -- their files WILL be removed by 'repos clean'.")

    # rmt-cli lists what it will delete and asks for its own confirmation.
    print()
    if confirm("Run 'rmt-cli repos clean' now to delete the mirrored files?", default=True):
        if not rmt.cli_run("repos", "clean"):
            warn("'repos clean' reported errors.")
    else:
        warn("Skipped. Disk space is NOT freed until you run 'rmt-cli repos clean'.")

    if confirm("Also run 'rmt-cli clean packages' (dangling files) -- dry run first?"):
        rmt.cli_run("clean", "packages", "--dry-run")
        if confirm("Proceed with the real 'clean packages'?"):
            if not rmt.cli_run("clean", "packages"):
                warn("'clean packages' reported errors.")


###############################################################################
# Main
###############################################################################
def parse_args():
    ap = argparse.ArgumentParser(
        description="Interactive, tree-aware product add/cleanup for SUSE RMT.")
    ap.add_argument("--db", default=os.environ.get("RMT_DB_NAME", "rmt"),
                    help="RMT database name (env RMT_DB_NAME, default: rmt)")
    ap.add_argument("--release-stage", default=os.environ.get("RMT_RELEASE_STAGE", "released"),
                    help="Only show products in this release stage (env RMT_RELEASE_STAGE, "
                         "default: released)")
    ap.add_argument("--auto-mirror", choices=("ask", "yes", "no"),
                    default=os.environ.get("RMT_AUTO_MIRROR", "ask"),
                    help="Run 'rmt-cli mirror' after enabling (env RMT_AUTO_MIRROR, default: ask)")
    ap.add_argument("--plain", action="store_true",
                    help="Use plain numbered menus instead of curses")
    return ap.parse_args()


def main():
    args = parse_args()
    use_curses = HAVE_CURSES and not args.plain and sys.stdin.isatty() and sys.stdout.isatty()
    if not use_curses and not args.plain and not HAVE_CURSES:
        warn("curses not available (SLES 15: zypper in python3-curses); using plain menus.")
    ui = CursesUI() if use_curses else PlainUI()

    rmt = Rmt(args.db)
    rmt.preflight()
    cat = Catalog(rmt, args.release_stage)
    cat.load()

    while True:
        if not cat.mirrored:
            info("Nothing mirrored yet -- going straight to Add.")
            add_flow(ui, cat, rmt, args.auto_mirror)
            if not cat.mirrored:
                print("Done.")
                return
            continue
        i = ui.menu("This RMT currently mirrors {} product(s). What do you want to do?"
                    .format(len(cat.mirrored)),
                    ["Add / enable products",
                     "Clean up (disable products + delete their mirrored files)"])
        if i is None:
            print("Done.")
            return
        if i == 0:
            add_flow(ui, cat, rmt, args.auto_mirror)
        else:
            cleanup_flow(ui, cat, rmt)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print()
        warn("Interrupted.")
        sys.exit(130)
