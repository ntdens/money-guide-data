"""Builds Money Guide's guide updates: what a fresh build of the guides changes for each
released plugin version.

    python tools/build_data.py --out fresh.lua --json-out current.json
    python tools/build_updates.py current.json bases updates

bases/<version>.json is the data that version shipped with (build_data.py's --json-out at
release time). For each one this writes updates/<version>.jsonl, which src/updates.lua in
that version fetches and applies. The file is JSON lines:

    {"format": 1, "base": "1.0.0", "generated": "2026-12-01", "guides": 12, "removed": 1}
    {"guide": "<key>", "data": {...}}     a guide that's new or different (whole guide)
    {"remove": "<key>"}                   a guide the wiki no longer has
    {"components": {...}}                 every invention component, when any changed
    {"limits": {"<id>": n, ...}}          buy limits that are new or different
    {"slots": {"<id>": "slot", ...}}      equipment slots that are new or different

Keys are build_data.py's guide_keys. A file is only rewritten when what it carries
changes, so an unchanged week doesn't make a commit.
"""

import datetime
import glob
import json
import os
import sys

FORMAT = 1
# A build with fewer guides than this share of a base's is taken for a failed download (the
# wiki down, a bucket query cut short), not the wiki dropping guides: nothing is written.
MIN_SHARE = 0.8


def dumps(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def changed_entries(base, current):
    return {k: v for k, v in current.items() if base.get(k) != v}


def update_lines(base, current):
    """The update's lines after the header, and its header counts."""
    lines, guides, removed = [], 0, 0
    for key in current["order"]:
        if base["guides"].get(key) != current["guides"][key]:
            lines.append(dumps({"guide": key, "data": current["guides"][key]}))
            guides += 1
    for key in base["order"]:
        if key not in current["guides"]:
            lines.append(dumps({"remove": key}))
            removed += 1
    if current["components"] != base["components"]:
        lines.append(dumps({"components": current["components"]}))
    for table in ("limits", "slots"):
        diff = changed_entries(base[table], current[table])
        if diff:
            lines.append(dumps({table: diff}))
    return lines, guides, removed


def main():
    if len(sys.argv) != 4:
        print(__doc__)
        sys.exit(2)
    current_path, bases_dir, out_dir = sys.argv[1:]
    with open(current_path, encoding="utf-8") as f:
        current = json.load(f)
    os.makedirs(out_dir, exist_ok=True)
    bases = sorted(glob.glob(os.path.join(bases_dir, "*.json")))
    if not bases:
        print("No bases in %s" % bases_dir)
        sys.exit(1)
    for path in bases:
        version = os.path.splitext(os.path.basename(path))[0]
        with open(path, encoding="utf-8") as f:
            base = json.load(f)
        if len(current["order"]) < MIN_SHARE * len(base["order"]):
            print("%s: the build has %d guides against the base's %d; not writing an update"
                  % (version, len(current["order"]), len(base["order"])))
            sys.exit(1)
        lines, guides, removed = update_lines(base, current)
        out = os.path.join(out_dir, version + ".jsonl")
        if os.path.exists(out):
            with open(out, encoding="utf-8") as f:
                old = f.read().split("\n")
            if [l for l in old[1:] if l] == lines:
                print("%s: unchanged (%d guides, %d removed)" % (version, guides, removed))
                continue
        header = {"format": FORMAT, "base": version, "generated": datetime.date.today().isoformat(),
                  "guides": guides, "removed": removed}
        with open(out, "w", encoding="utf-8", newline="\n") as f:
            f.write("\n".join([dumps(header)] + lines) + "\n")
        print("%s: %d guides, %d removed, %d KB" % (version, guides, removed, os.path.getsize(out) // 1024))


if __name__ == "__main__":
    main()
