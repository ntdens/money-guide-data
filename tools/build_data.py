"""Builds src/guides_data.lua from the RuneScape Wiki's money making guides.

Run from the money-guide folder:   python tools/build_data.py
Add --cache DIR to keep the downloads and reuse them on the next run (handy while
changing the parser); without it everything is downloaded fresh.

Sources (all public, read-only):
  * runescape.wiki Bucket "money_making_guide": every guide's inputs, outputs, kills per
    hour and requirements, with the wiki's own prices at the time it was saved.
  * runescape.wiki Bucket "quest_id": quest page name -> the game's quest id, so the plugin
    can ask the client whether a quest is done.
  * runescape.wiki Bucket "item_id": item page name -> item id, for untradeable items.
  * prices.runescape.wiki /api/v2/rs/mapping: GE item name -> item id (what GE Price
    Library is keyed by).

Wiki content is CC BY-NC-SA 3.0; the plugin's README credits it.
"""

import argparse
import collections
import datetime
import html
import html.parser
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

WIKI_API = "https://runescape.wiki/api.php"
MAPPING_URL = "https://prices.runescape.wiki/api/v2/rs/mapping"
USER_AGENT = "money-guide-plugin-data-builder/1.0"
HERE = os.path.dirname(os.path.abspath(__file__))
OUT_PATH = os.path.join(HERE, "..", "src", "guides_data.lua")


# ---------------------------------------------------------------------------------------
# Downloading
# ---------------------------------------------------------------------------------------

def fetch(url, cache_dir, cache_name):
    if cache_dir:
        path = os.path.join(cache_dir, cache_name)
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                return f.read()
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=60) as resp:
        text = resp.read().decode("utf-8")
    if cache_dir:
        os.makedirs(cache_dir, exist_ok=True)
        with open(os.path.join(cache_dir, cache_name), "w", encoding="utf-8") as f:
            f.write(text)
    time.sleep(0.5)  # be gentle with the wiki
    return text


def bucket_all(bucket, fields, cache_dir, page_size=5000):
    """Every row of a wiki Bucket, a page at a time."""
    rows, offset = [], 0
    while True:
        query = "bucket('%s').select(%s).limit(%d).offset(%d).run()" % (
            bucket, ",".join("'%s'" % f for f in fields), page_size, offset)
        url = WIKI_API + "?" + urllib.parse.urlencode(
            {"action": "bucket", "query": query, "format": "json"})
        data = json.loads(fetch(url, cache_dir, "%s_%d.json" % (bucket, offset)))
        if "bucket" not in data:
            raise RuntimeError("Bucket %s query failed: %s" % (bucket, str(data)[:300]))
        page = data["bucket"]
        rows.extend(page)
        if len(page) < page_size:
            return rows
        offset += page_size


# ---------------------------------------------------------------------------------------
# Requirement markup
# ---------------------------------------------------------------------------------------
# Guides store requirements as rendered HTML, e.g.
#   <span class="mmg-req mmg-skill" data-mmg-skill="mining" data-mmg-level="80"
#         data-mmg-imp="">...</span>
# with "or" choices wrapped in <span class="mmg-req mmg-req-or">...</span>.
# data-mmg-imp is "" or "required" (needed), "recommended" or "optional".

class ReqParser(html.parser.HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []  # one entry per open <span>: the req node it opened, or None
        self.root = []   # top-level requirement nodes
        self.tokens = [] # top level in order: ("node", node) or ("text", str)

    def handle_data(self, data):
        if not self.stack:
            self.tokens.append(("text", data))
            return
        owner = next((n for n in reversed(self.stack) if n is not None and n["t"] != "or"), None)
        if owner is not None and "file" not in owner:
            m = re.search(r"\[\[\s*File:([^|\]]+)", data)
            if m:
                owner["file"] = m.group(1).strip()

    def _current_group(self):
        for node in reversed(self.stack):
            if node is not None and node["t"] == "or":
                return node
        return None

    def handle_starttag(self, tag, attrs):
        if tag != "span":
            return
        a = dict(attrs)
        classes = (a.get("class") or "").split()
        node = None
        if "mmg-req-or" in classes:
            node = {"t": "or", "imp": a.get("data-mmg-imp"), "opts": []}
        elif "mmg-skill" in classes and a.get("data-mmg-skill"):
            m = re.match(r"\s*(\d+)", a.get("data-mmg-level") or "")
            if m:
                node = {"t": "skill", "skill": a["data-mmg-skill"].strip().lower(),
                        "level": int(m.group(1)), "imp": a.get("data-mmg-imp")}
        elif "mmg-quest" in classes and a.get("data-mmg-quest"):
            node = {"t": "quest", "name": html.unescape(a["data-mmg-quest"]).strip(),
                    "imp": a.get("data-mmg-imp")}
        elif "mmg-item" in classes and a.get("data-mmg-item"):
            num = re.match(r"\s*([\d.]+)", a.get("data-mmg-num") or "")
            node = {"t": "item", "name": html.unescape(a["data-mmg-item"]).strip(),
                    "num": float(num.group(1)) if num else 1, "imp": a.get("data-mmg-imp")}
        if node is not None:
            group = self._current_group()
            if group is not None:
                group["opts"].append(node)
            elif not self.stack:
                self.root.append(node)
                self.tokens.append(("node", node))
            else:
                self.root.append(node)
        self.stack.append(node)

    def handle_endtag(self, tag):
        if tag == "span" and self.stack:
            self.stack.pop()


def importance(value):
    value = (value or "").strip().lower()
    if value in ("", "required"):
        return "req"
    if value == "recommended":
        return "rec"
    return "opt"


def note_text(text):
    """' for [[Abyssal titan]])' -> 'for Abyssal titan'."""
    text = strip_wiki(text)
    text = re.sub(r"\{\{[^{}]*\}\}", "", text)
    text = re.sub(r"\s+", " ", text).strip(" ()*:;,.-\u2013")
    return text


def parse_line(markup):
    """One wiki list line of requirements. Requirements joined by a plain "or" become one
    choice; one in brackets ("40 Runecrafting (105 for the expansive pouch)") is an extra,
    so it's only recommended; the text after a requirement is its reason."""
    parser = ReqParser()
    parser.feed(markup)
    if not any(kind == "node" for kind, _ in parser.tokens):
        return []
    entries = []          # [node, note text parts, in brackets]
    before = ""
    for kind, value in parser.tokens:
        if kind == "text":
            if entries:
                entries[-1][1].append(value)
            before += value
            continue
        node = value
        if node["t"] == "or":
            opts = [n for n in node["opts"] if n["t"] != "or"]
            if not opts:
                before = ""
                continue
            imp = node["imp"] if node["imp"] is not None else opts[0]["imp"]
            node = {"t": "or", "opts": opts, "imp": imp}
        between = entries[-1][1] if entries else []
        joined = "".join(between)
        if entries and re.match(r"^\s*or\b", strip_wiki(joined)) and "(" not in joined:
            # "A or best B": one choice
            prev = entries[-1][0]
            if prev["t"] != "or":
                prev = {"t": "or", "opts": [prev], "imp": prev["imp"]}
                entries[-1][0] = prev
            prev["opts"].extend(node["opts"] if node["t"] == "or" else [node])
            entries[-1][1] = []
        else:
            bracketed = before.rstrip().endswith("(")
            if bracketed and (node.get("imp") or "") in ("", "required"):
                node["imp"] = "recommended"
            entries.append([node, [], bracketed])
        before = ""
    out = []
    # Text before the first requirement: a count ("2 Farm totems") or a qualifier that starts
    # its reason ("Rabbit tier 2 Farm totem perk recommended").
    prefix = ""
    for kind, value in parser.tokens:
        if kind == "node":
            break
        prefix += value
    prefix = note_text(prefix)
    for index, (node, parts, bracketed) in enumerate(entries):
        text = "".join(parts)
        if bracketed:
            text = text.split(")", 1)[0]
        note = note_text(text)
        if index == 0 and prefix:
            count = re.fullmatch(r"(\d+)x?", prefix)
            if count and node["t"] == "item":
                node["num"] = float(count.group(1))
            elif not count:
                note = (prefix + " " + note).strip()
        # "... perk recommended": the line says it's only recommended.
        if re.search(r"(?i)\brecommended\b", note) and (node.get("imp") or "") in ("", "required"):
            node["imp"] = "recommended"
        note = re.sub(r"(?i)\s*\brecommended\b\.?", "", note).strip(" ,.")
        # Words joining two requirements on one line ("A and B", "84 Invention with an urn")
        # aren't reasons.
        if re.fullmatch(r"(?i)(and|with|plus|or|&|and/or|and a|with a|with an|then)", note):
            note = ""
        # Fragments: a plural "s" after a link, bare numbers, or words leading into the next
        # requirement ("for", "then a", "switch with").
        words = note.split()
        if len(note) < 3 or re.fullmatch(r"[\d\W_]+", note) or (words and words[-1].lower() in
                {"and", "or", "with", "for", "then", "a", "an", "if", "under", "to", "the", "of", "plus"}):
            note = ""
        if note:
            node["note"] = note[:120]
        out.append(node)
    return out


def parse_reqs(markup):
    if not markup or markup == "None":
        return []
    out = []
    for line in re.split(r"\n+", markup):
        out.extend(parse_line(line))
    return out


# ---------------------------------------------------------------------------------------
# Cleaning text
# ---------------------------------------------------------------------------------------

def strip_wiki(text):
    """'Killing [[chicken]]s' -> 'Killing chickens'; '[[a|b]]' -> 'b'."""
    text = text or ""
    text = re.sub(r"\[\[(?:[^\]|]*\|)?([^\]]*)\]\]", r"\1", text)
    text = re.sub(r"'''?", "", text)
    text = re.sub(r"<[^>]+>", "", text)
    return html.unescape(text).strip()


def norm(name):
    return re.sub(r"\s+", " ", (name or "").strip().lower())


CATEGORIES = {
    "processing": "Processing", "gathering": "Gathering", "collecting": "Collecting",
    "divination": "Gathering", "combat": "Combat",
}


def category_of(raw):
    raw = (raw or "").strip()
    if not raw:
        return "Other", None
    main, _, sub = raw.partition("/")
    cat = CATEGORIES.get(main.strip().lower(), main.strip().title() or "Other")
    sub = sub.strip().title() or None
    if sub == "Medium":
        sub = "Mid"
    return cat, sub


# ---------------------------------------------------------------------------------------
# Strategy text, from the guide pages' wikitext
# ---------------------------------------------------------------------------------------
# Each guide box ({{Mmgtable ...}}) has a Details parameter, and pages often carry on with
# more prose after the box (or after each tab's box). Both make up the strategy. The
# wikitext is turned into plain text: links keep their label, a few common templates keep
# their text, and everything else (parser functions, tables, images) is dropped.



def matching_braces(text, start):
    """Index just past the '}}' closing the '{{' at start, or len(text)."""
    depth, i = 0, start
    while i < len(text) - 1:
        pair = text[i:i + 2]
        if pair == "{{":
            depth += 1
            i += 2
        elif pair == "}}":
            depth -= 1
            i += 2
            if depth == 0:
                return i
        else:
            i += 1
    return len(text)


def split_top(body, sep="|"):
    """Split on sep outside nested {{ }} and [[ ]]."""
    parts, depth, cur, i = [], 0, [], 0
    while i < len(body):
        two = body[i:i + 2]
        if two in ("{{", "[["):
            depth += 1
            cur.append(two)
            i += 2
            continue
        if two in ("}}", "]]"):
            depth -= 1
            cur.append(two)
            i += 2
            continue
        if body[i] == sep and depth == 0:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(body[i])
        i += 1
    parts.append("".join(cur))
    return parts


def template_params(inner):
    """'Name|a|k=v' -> (name, [positional], {named})."""
    parts = split_top(inner)
    name = parts[0].strip()
    pos, named = [], {}
    for p in parts[1:]:
        m = re.match(r"\s*([^=\[\]{}|]+?)\s*=(.*)$", p, re.S)
        if m:
            named[m.group(1).strip()] = m.group(2).strip()
        else:
            pos.append(p.strip())
    return name, pos, named


def find_templates(text, name_re):
    """[(start, end, inner)] for top-level-or-nested {{name ...}} matching name_re."""
    out = []
    for m in re.finditer(r"\{\{\s*(" + name_re + r")\s*[|}\n]", text, re.I):
        start = m.start()
        end = matching_braces(text, start)
        out.append((start, end, text[start + 2:end - 2]))
    return out


KEEP_FIRST = {"plink", "plinkp", "plinkt", "pslink", "ilink", "mmgreq", "skill clickpic", "clickpic",
              "nowrap", "sic", "small", "nobold", "nl", "keypress", "kbd", "chat", "ph", "pagename",
              "scm", "perk link", "nocoins", "x", "fairycode", "ticks"}


def ordinal(n):
    try:
        n = int(n)
    except ValueError:
        return n
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return "%d%s" % (n, suffix)


def expand_templates(text, variables):
    """Replace templates with plain text, innermost first."""
    for _ in range(5000):  # one template per pass; formula-heavy pages have hundreds
        m = None
        # innermost: a {{ with no {{ inside before its }}
        for mm in re.finditer(r"\{\{((?:(?!\{\{|\}\}).)*)\}\}", text, re.S):
            m = mm
            break
        if not m:
            break
        inner = m.group(1)
        name, pos, named = template_params(inner)
        lname = name.lower()
        rep = ""
        if lname.startswith("#var:"):
            rep = variables.get(name[5:].strip().lower(), "")
        elif lname.startswith("#expr") or lname in ("formatnum", "round", "matcost", "potioncost", "spellcost"):
            rep = "[calculated]"  # a number the wiki works out live
        elif lname.startswith("#"):
            rep = ""  # other parser functions (#if, ...) don't read as prose
        elif lname in KEEP_FIRST:
            rep = named.get("txt") or (pos[0] if pos else "")
            if lname == "mmgreq" and pos and pos[0].lower() == "or":
                rep = " or ".join(p for p in pos[1:] if p) or ""
        elif lname in ("scp", "skillreq"):
            if len(pos) >= 2:
                rep = "%s %s" % (pos[1], pos[0])
            elif pos:
                rep = pos[0]
        elif lname in ("coins", "mmgcoins", "coinssort"):
            rep = (pos[0].strip() + " coins") if pos and pos[0].strip() else "coins"
        elif lname in ("gep", "geprice", "gevalue", "ge price", "gept"):
            rep = "[GE price]"  # a live price on the wiki
        elif lname == "floornumber":
            rep = (ordinal(pos[0]) + " floor") if pos else "floor"
        elif lname == "!":
            rep = "|"
        text = text[:m.start()] + rep + text[m.end():]
    return text


# Strategy text is plain lines, with a few tagged lines the plugin draws specially:
#   "@h Title"                 a section heading (an accordion in the guide window)
#   "- text"                   a list item
#   "@eq slot:id,slot:id,..."  worn equipment by slot (an equipment grid)
#   "@inv id*qty,id,0,..."     a backpack, slot by slot, 0 = empty (an inventory grid)
#   "@th a ¦ b" / "@tr a ¦ b"  a table's header row / a row
CELL = " \u00a6 "
EQUIPMENT_SLOTS = {
    "head": "head", "helm": "head", "helmet": "head", "hat": "head",
    "cape": "cape", "back": "cape",
    "neck": "neck", "amulet": "neck", "necklace": "neck",
    "ammo": "ammo", "ammunition": "ammo", "quiver": "ammo",
    "weapon": "weapon", "weap": "weapon", "mainhand": "weapon", "main": "weapon", "2h": "weapon",
    "body": "body", "torso": "body", "chest": "body",
    "shield": "shield", "offhand": "shield", "off-hand": "shield", "off": "shield",
    "legs": "legs", "leg": "legs",
    "hands": "hands", "gloves": "hands", "glove": "hands",
    "feet": "feet", "boots": "feet", "boot": "feet",
    "ring": "ring", "aura": "aura", "pocket": "pocket",
    # infobox_bonuses' equipment_slot words
    "main hand weapon": "weapon", "2h weapon": "weapon", "off-hand weapon": "shield",
}
MAX_TABLE_COLUMNS = 5


def blocks_from_templates(text, item_id_of):
    """{{Equipment}}, {{Inventory}}, {{Checklist}} and {{Action bar}} -> tagged lines."""
    def item_ref(name):
        name = strip_wiki(name).strip()
        if not name or item_id_of is None:
            return None
        return item_id_of(name)

    for _ in range(200):
        found = find_templates(text, r"Equipment|Inventory|Checklist|Action bar")
        if not found:
            break
        start, end, inner = found[0]
        name, pos, named = template_params(inner)
        kind = name.strip().lower()
        out = ""
        if kind == "equipment":
            slots = []
            for key, value in named.items():
                slot = EQUIPMENT_SLOTS.get(key.strip().lower())
                item_id = item_ref(value) if slot else None
                if item_id:
                    slots.append("%s:%d" % (slot, item_id))
            if slots:
                out = "\n@eq " + ",".join(slots) + "\n"
        elif kind == "inventory":
            cells, known = [], 0
            for value in pos[:28]:
                value = value.strip()
                qty = 1
                m = re.match(r"^(.*?)\\\s*([\d,]+)\s*$", value)
                if m:
                    value, qty = m.group(1), int(m.group(2).replace(",", "") or 1)
                item_id = item_ref(value)
                if item_id:
                    known += 1
                    cells.append("%d*%d" % (item_id, qty) if qty > 1 else str(item_id))
                else:
                    cells.append("0")
            if known:
                out = "\n@inv " + ",".join(cells) + "\n"
        elif kind == "checklist":
            out = "\n" + "|".join(pos) + "\n"
        elif kind == "action bar":
            names = [strip_wiki(v) for v in pos if strip_wiki(v)]
            if names:
                out = "\nAction bar: " + ", ".join(names) + "\n"
        text = text[:start] + out + text[end:]
    return text


def table_lines(body):
    """A wikitable's body ('{|' to '|}') -> '@th'/'@tr' lines, or its @eq/@inv lines when
    it's only a layout table around equipment and inventory."""
    tagged = [l for l in body.split("\n") if l.startswith("@eq ") or l.startswith("@inv ")]
    if tagged:
        return "\n".join(tagged)
    rows, cur, header = [], None, False
    for line in body.split("\n")[1:]:
        line = line.rstrip()
        if line.startswith("|}"):
            break
        if line.startswith("|-") or line.startswith("|+"):
            if cur:
                rows.append((header, cur))
            cur, header = [], False
            continue
        if line.startswith("!") or line.startswith("|"):
            if cur is None:
                cur, header = [], False
            is_header = line.startswith("!")
            cells = split_top(line[1:], "!" if is_header else "|")
            if is_header:
                cells = [c for c in "!!".join(cells).split("!!")]
            else:
                cells = [c for c in "||".join(cells).split("||")] if "||" in line else [line[1:]]
            for cell in cells:
                parts = split_top(cell, "|")
                cur.append(parts[-1].strip())
            header = header or (is_header and len(cur) == len(cells))
        elif cur:
            cur[-1] += "\n" + line.strip()
    if cur:
        rows.append((header, cur))
    out = []
    for is_header, cells in rows:
        if not any(c.strip() for c in cells):
            continue
        # A cell's line breaks and list items become ", " so the row stays on one line.
        cells = [re.sub(r"\s*(?:<br\s*/?>|\n\s*[*#]*)\s*", ", ", c, flags=re.I).strip(" ,") for c in cells]
        out.append(("@th " if is_header else "@tr ") + CELL.join(cells))
    return "\n".join(out)


def tidy_tables(lines):
    """Drop columns empty in every row of a table and cap its width."""
    out, i = [], 0
    while i < len(lines):
        if not (lines[i].startswith("@th ") or lines[i].startswith("@tr ")):
            out.append(lines[i])
            i += 1
            continue
        j = i
        while j < len(lines) and (lines[j].startswith("@th ") or lines[j].startswith("@tr ")):
            j += 1
        rows = [(l[:4], [c.strip() for c in l[4:].split(CELL.strip())]) for l in lines[i:j]]
        width = max(len(c) for _, c in rows)
        keep = [k for k in range(width)
                if any(k < len(c) and c[k] for tag, c in rows if tag == "@tr ")][:MAX_TABLE_COLUMNS]
        data_rows = sum(1 for tag, _ in rows if tag == "@tr ")
        if keep and data_rows:
            for tag, cells in rows:
                vals = [cells[k] if k < len(cells) else "" for k in keep]
                if any(vals):
                    out.append(tag + CELL.join(vals))
        i = j
    return out


def wikitext_to_plain(text, variables, item_id_of=None):
    text = re.sub(r"<!--.*?-->", "", text, flags=re.S)
    text = re.sub(r"<ref[^>/]*/>", "", text)
    text = re.sub(r"<ref.*?</ref>", "", text, flags=re.S)
    text = re.sub(r"__\w+__", "", text)
    text = blocks_from_templates(text, item_id_of)
    # Tables: innermost first, into tagged rows.
    for _ in range(200):
        start = text.rfind("{|")
        if start < 0:
            break
        end = text.find("\n|}", start)
        end = end + 3 if end >= 0 else len(text)
        text = text[:start] + "\n" + table_lines(text[start:end]) + "\n" + text[end:]
    text = expand_templates(text, variables)
    text = re.sub(r"\[\[[a-z]{2,3}(?:-[a-z]+)?:[^\]]*\]\]", "", text)  # other-language links
    text = re.sub(r"\[\[(?:File|Image|Category|Media):[^\[\]]*(?:\[\[[^\]]*\]\][^\[\]]*)*\]\]", "", text, flags=re.I)
    text = re.sub(r"\[\[(?:[^\]|]*\|)?([^\]]*)\]\]", r"\1", text)
    text = re.sub(r"\[https?://\S+\s+([^\]]+)\]", r"\1", text)
    text = re.sub(r"\[https?://\S+\]", "", text)
    text = re.sub(r"'{2,}", "", text)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"</?(?:tabber|div|span|center|small|big|sup|sub|u|s|p|b|i|gallery|noinclude|includeonly|onlyinclude)[^>]*>", "", text, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    lines = []
    for line in text.split("\n"):
        line = line.strip()
        if line.startswith("@eq ") or line.startswith("@inv "):
            lines.append(line)
            continue
        if line.startswith("@th ") or line.startswith("@tr "):
            lines.append(line[:4] + re.sub(r"[ \t]+", " ", line[4:]).strip())
            continue
        if not line or line in ("}}", "|-|", "{{", "|}") or re.match(r"^[^=]{1,60}=\s*$", line):
            continue  # blank, leftover template ends, tabber tab titles ("Solo=")
        heading = re.match(r"^(=+)\s*(.*?)\s*\1$", line)
        if heading:
            line = "@h " + heading.group(2).strip()
        elif line[:1] in "*#":
            line = "- " + line.lstrip("*#: ").strip()
        elif line.startswith(":"):
            line = line.lstrip(": ")
        line = re.sub(r"\s+", " ", line)
        if line and line not in ("-", ":", "@h"):
            lines.append(line)
    # A heading with nothing under it before the next heading says nothing.
    lines = tidy_tables(lines)
    kept = []
    for k, line in enumerate(lines):
        nxt = lines[k + 1] if k + 1 < len(lines) else None
        if line.startswith("@h ") and (nxt is None or nxt.startswith("@h ")):
            continue
        kept.append(line)
    return "\n".join(kept).strip()


def strategies_for_page(wikitext, item_id_of=None):
    """{version or None: strategy text} for each guide box on a page."""
    variables = vardefines(wikitext)
    boxes = find_templates(wikitext, r"Mmgtable(?: recurring)?")
    # On tabbed pages, prose after the last </tabber> is shared by every tab.
    last_tabber = wikitext.lower().rfind("</tabber>")
    shared = wikitext[last_tabber + len("</tabber>"):] if last_tabber >= 0 else ""
    out = {}
    for i, (start, end, inner) in enumerate(boxes):
        _, _, named = template_params(inner)
        box_vars = vardefines(named.get("Define variables", ""), dict(variables))
        # The box's own values ({{#var:kph}} in "assumes 25 kills per hour").
        for key, value in named.items():
            box_vars.setdefault(key.lower(), value if re.fullmatch(r"[\d.,]+", value or "") else "")
        after_end = boxes[i + 1][0] if i + 1 < len(boxes) else len(wikitext)
        after = wikitext[end:after_end]
        # This box's own prose stops at the next tab or the end of the tabs.
        after = re.split(r"\n\s*\|-\||</tabber>", after, flags=re.I)[0]
        parts = [named.get("Details", ""), after]
        if last_tabber >= 0 and start < last_tabber:
            parts.append(shared)
        text = wikitext_to_plain("\n".join(parts), box_vars, item_id_of)
        out[strip_wiki(named.get("Version", "")).lower() or None] = text
    return out


def trim_strategy(text):
    """The whole strategy is kept: each guide has its own window to scroll."""
    return text.strip()


# Whether a guide is done alone or with others. The wiki has no field for it, so this goes by
# the guide's name and tab ("(Duo)", "Trio", "4-player") first. Otherwise the text decides:
# saying a team is needed makes it "group"; just mentioning duoing or a partner as an option
# makes it "either"; anything else is "solo".
GROUP_NAME = re.compile(r"\b(duo|trio|team|group|mass|party|squad|\d\s*-?\s*man|[2-9]s"
                        r"|[2-9]\s*-?\s*(?:players?|persons?|people))\b", re.I)
SOLO_NAME = re.compile(r"\bsolo\b", re.I)
GROUP_REQUIRED = re.compile(r"\b(requires? (?:a |at least \w+ )?(?:team|group|partner|other players?)"
                            r"|(?:must|need to|needs to) be (?:done|completed) (?:with|in) a (?:team|group)"
                            r"|cannot be (?:done|soloed) solo|can(?:no|')t be soloed)\b", re.I)
GROUP_OPTIONAL = re.compile(r"\b(duo(?:ing|ed)?|trio(?:ing)?|team of|group of|teammates?|with (?:a|your) "
                            r"(?:team|group|partner|clan)|mass(?:es|ing)?)\b", re.I)


# Content that's wrongly guessed even with the boss page: guide name (lowercase) -> size.
# Add to this when a guide shows up under the wrong group size.
GROUP_OVERRIDES = {}

# Farm totem requirements name the animal whose totem perk is wanted ("Rabbit tier 2 Farm totem
# perk"); for guides whose requirement line doesn't, the species and tier from their text.
FARM_PERK_OVERRIDES = {
    # "One elder Arcane Apoterrasaur ... in each of the large dinosaur pens with farm totems
    # placed to activate their tier 2 perk."
    "Money making guide/Crafting air runes with a wicked hood": ("arcane apoterrasaur", 2),
}


def farm_perk(node, page):
    """{species, tier} for a Farm totem requirement, or None."""
    m = re.search(r"(?i)\b([a-z][a-z ]*?)\s+tier\s+(\d)", node.get("note") or "")
    if m:
        return {"species": m.group(1).strip().lower(), "tier": int(m.group(2))}
    if page in FARM_PERK_OVERRIDES:
        species, tier = FARM_PERK_OVERRIDES[page]
        return {"species": species, "tier": tier}
    return None


# ---------------------------------------------------------------------------------------
# Boss pages
# ---------------------------------------------------------------------------------------
# Combat guides link the monster in their activity ("Killing [[Amascut, the Devourer]]").
# When that page is a boss's, it tells us who can fight it ("a boss fight for teams of up to
# 5 players", "the toughest solo boss", solo achievements) and gives a short introduction.

BOSS_MARK = re.compile(r"\[\[Bosses\|boss|\bboss (?:monster|fight)\b|\{\{HasStrategy", re.I)
BOSS_TEAMS = re.compile(r"\b(teams? of (?:up to )?(?:\d|one|two|three|four|five|seven)|group boss|up to \d+ players"
                        r"|raid(?:s| group|ing)?\b|form a (?:raid )?group|for (?:a )?(?:team|group)s?\b)", re.I)
BOSS_SOLOABLE = re.compile(r"(\{\{Achievement\|[^}]*\(solo\)|\bteams? of 1\b|\bteam of one\b|\b1 to \d players"
                           r"|\bsolo encounters?\b|\bcan be soloed\b|\bsoloable\b|\bsolo or (?:in a )?(?:duo|group|team))", re.I)
BOSS_INTRO_MAX = 600


def activity_link(activity):
    m = re.search(r"\[\[([^\]|#]+)", activity or "")
    return m.group(1).strip() if m else None


def analyze_boss(wikitext):
    """{size: "group"/"either"/None, intro} for a boss page, or None if it isn't one."""
    if "{{Infobox Monster" not in wikitext and "{{Multi Infobox" not in wikitext:
        return None
    if not BOSS_MARK.search(wikitext[:6000]):
        return None
    # Who can fight it is said in the lead, before the first heading. (Elsewhere "raid" and
    # "a team of two" turn up in lore and world-first trivia.) Solo achievements and notes
    # can be anywhere.
    heading = re.search(r"^==", wikitext, re.M)
    lead = wikitext[:heading.start()] if heading else wikitext
    size = None
    if BOSS_TEAMS.search(lead):
        size = "either" if BOSS_SOLOABLE.search(wikitext) else "group"
    # The introduction: the lead's first real line once markup is gone.
    intro = ""
    for line in wikitext_to_plain(lead, {}).split("\n"):
        if len(line) > 40 and not line.startswith("- "):
            intro = line
            break
    if len(intro) > BOSS_INTRO_MAX:
        cut = intro.rfind(". ", 0, BOSS_INTRO_MAX)
        intro = intro[:cut + 1] if cut > 0 else intro[:BOSS_INTRO_MAX] + " ..."
    return {"size": size, "intro": intro}


def group_size(name, strategy, boss=None):
    if name.lower() in GROUP_OVERRIDES:
        return GROUP_OVERRIDES[name.lower()]
    if SOLO_NAME.search(name):
        return "solo"
    if GROUP_NAME.search(name):
        return "group"
    if boss and boss.get("size"):
        return boss["size"]
    if GROUP_REQUIRED.search(strategy or ""):
        return "group"
    if GROUP_OPTIONAL.search(strategy or ""):
        return "either"
    return "solo"


# ---------------------------------------------------------------------------------------
# Calculated values
# ---------------------------------------------------------------------------------------
# Some entries are priced by a wiki formula over GE prices ("calcvalue"), such as
#   {{GETotalqty|name1=Emerald necklace|name2=Vibrant energy|qty2=45}}  or
#   {{potioncost|Elder overload}}  (Module:Potion price, from its recipe table).
# Each formula is a sum of GE prices times amounts, so it's turned into a recipe the plugin
# prices from live data: a constant plus { GE id: amount }. The wiki's guide prices are only
# used here, to check each recipe lands near the wiki's stored value; they're never
# written out. Formulas it can't follow leave the entry unpriced.

POTION_DATA_PAGE = "Module:Potion price/data"
GE_PRICES_PAGE = "Module:GEPrices/data.json"
SEP = "¦"  # the bucket stores a template's "|" as a broken bar


class Unsupported(Exception):
    pass


class Linear:
    """const + sum(amount * price of GE id) + sum(amount * price of an invention component).
    zero_floor: max(0, ...) of it. comps name entries of Linear.choices (see Choice)."""

    choices = {}  # component name -> Choice, filled by Calc.component

    def __init__(self, const=0.0, terms=None, zero_floor=False, comps=None):
        self.const, self.terms, self.zero_floor = float(const), dict(terms or {}), zero_floor
        self.comps = dict(comps or {})

    def plus(self, other, sign=1):
        if self.zero_floor or other.zero_floor:
            raise Unsupported("arithmetic on max()")
        terms, comps = dict(self.terms), dict(self.comps)
        for k, v in other.terms.items():
            terms[k] = terms.get(k, 0.0) + sign * v
        for k, v in other.comps.items():
            comps[k] = comps.get(k, 0.0) + sign * v
        return Linear(self.const + sign * other.const, terms, comps=comps)

    def times(self, k):
        if self.zero_floor:
            raise Unsupported("arithmetic on max()")
        return Linear(self.const * k, {i: v * k for i, v in self.terms.items()},
                      comps={n: v * k for n, v in self.comps.items()})

    def is_const(self):
        return not any(self.terms.values()) and not any(self.comps.values())

    def value(self, price_of):
        """With price_of(id) -> price or None (None counts as 0; a component with no priced
        option counts as 0 too). Only for build-time checks."""
        v = self.const + sum(a * (price_of(i) or 0) for i, a in self.terms.items())
        v += sum(a * (Linear.choices[n].value(price_of) or 0) for n, a in self.comps.items())
        return max(0.0, v) if self.zero_floor else v

    def strict_value(self, price_of):
        """The value, or None when a GE id in it has no price (a component's options)."""
        if any(price_of(i) is None for i, a in self.terms.items() if a):
            return None
        return self.value(price_of)


class Choice:
    """An invention component's price as Module:Component costs works it out: from each
    option (an item to disassemble: its price per component, a Linear), the cheapest ("min"),
    the mean ("avg") or the mean weighted by trade volume ("wavg"). The plugin does the same
    with live prices; here it's only for checks."""

    def __init__(self, method, options):
        self.method, self.options = method, options  # options: [(Linear, weight)]

    def value(self, price_of):
        vals = [(o.strict_value(price_of), w) for o, w in self.options]
        vals = [(v, w) for v, w in vals if v is not None]
        if not vals:
            return None
        if self.method == "min":
            return min(v for v, _ in vals)
        if self.method == "wavg" and sum(w for _, w in vals) > 0:
            return sum(v * w for v, w in vals) / sum(w for _, w in vals)
        return sum(v for v, _ in vals) / len(vals)


# Templates Calc prices itself; the expander leaves them in place (with their arguments
# expanded) and expands every other template into its source.
CALC_TEMPLATES = {"gep", "getotal", "getotalqty", "potioncost", "max", "cvexpr",
                  "average drop value", "cvp", "calcvalue", "matcost", "mcp"}


def to_calc(wikitext):
    """Wikitext ({{GEP|x}}) -> the bucket's syntax that Calc reads ({GEP¦x})."""
    return wikitext.replace("{{", "{").replace("}}", "}").replace("|", SEP)


def to_wikitext(text):
    return text.replace("{", "{{").replace("}", "}}").replace(SEP, "|")


def parse_wikitext(s, i=0, close=None):
    """Wikitext -> (parts, end): parts split at top-level "|" (only inside a template or
    parameter, i.e. when close is set), each a list of strings and nodes:
    ("tpl", parts) for {{...}}, ("param", parts) for {{{...}}}."""
    parts, cur, buf = [], [], []

    def flush():
        if buf:
            cur.append("".join(buf))
            del buf[:]

    while i < len(s):
        if close and s.startswith(close, i):
            flush()
            parts.append(cur)
            return parts, i + len(close)
        if s.startswith("{{", i):
            run = i
            while run < len(s) and s[run] == "{":
                run += 1
            flush()
            if run - i == 3:
                sub, i = parse_wikitext(s, i + 3, "}}}")
                cur.append(("param", sub))
            else:
                sub, i = parse_wikitext(s, i + 2, "}}")
                cur.append(("tpl", sub))
            continue
        if s.startswith("[[", i):
            end = s.find("]]", i)
            if end > 0:
                buf.append(s[i:end + 2])
                i = end + 2
                continue
        if close and s[i] == "|":
            flush()
            parts.append(cur)
            cur = []
            i += 1
            continue
        buf.append(s[i])
        i += 1
    if close:
        raise Unsupported("unclosed " + close)
    flush()
    parts.append(cur)
    return parts, i


def split_assignment(part):
    """A template argument's nodes -> (name nodes, value nodes) at its first top-level "=",
    or (None, part)."""
    for n, node in enumerate(part):
        if isinstance(node, str) and "=" in node:
            left, right = node.split("=", 1)
            return part[:n] + [left], [right] + part[n + 1:]
    return None, part


def include_part(source):
    """What a template page transcludes: its <onlyinclude> parts if any, else everything
    outside <noinclude>, without comments."""
    source = re.sub(r"<!--.*?-->", "", source, flags=re.S)
    only = re.findall(r"<onlyinclude>(.*?)</onlyinclude>", source, re.S)
    if only:
        source = "".join(only)
    source = re.sub(r"<noinclude>.*?(</noinclude>|$)", "", source, flags=re.S)
    return re.sub(r"</?includeonly>", "", source)


class Wiki:
    """The wiki pieces Calc reads beyond GE prices: template sources (expanded here),
    items' stored formulas (Template:CVP) and drop tables (Template:Average drop value)."""

    def __init__(self, cache_dir, calculated_values):
        self.cache_dir, self.calculated_values = cache_dir, calculated_values
        self.sources, self.drop_rows = {}, {}
        self._invention = None

    def invention(self):
        """What Module:Component costs reads, downloaded on first use: (its component data,
        short names -> component names, disassembly data by item name, GE trade volumes and
        buy limits by item name; volumes and limits only pick which items count)."""
        if self._invention is None:
            definitions = lua_table(wiki_page("Module:Component costs/data", self.cache_dir, "component_costs.json"))
            short_names = lua_table(wiki_page("Module:Disassemble/mats", self.cache_dir, "disassemble_mats.json"))
            rows = {}
            for row in bucket_all("disassembly", ["page_name", "recurring_cost", "json"], self.cache_dir):
                try:
                    d = json.loads(row.get("json") or "{}")
                except ValueError:
                    continue
                if d.get("name") and not d.get("nocalc"):
                    d["recurring_cost"] = row.get("recurring_cost")
                    rows.setdefault(d["name"], d)
            volumes = json.loads(wiki_page("Module:GEVolumes/data.json", self.cache_dir, "gevolumes.json"))
            limits = json.loads(wiki_page("Module:GELimits/data.json", self.cache_dir, "gelimits.json"))
            self._invention = (definitions, short_names, rows, volumes, limits)
        return self._invention

    def template_source(self, name):
        """A template page's wikitext (following redirects), or None if there's no such page."""
        title = "Template:" + name.strip().replace("_", " ")
        if title not in self.sources:
            self.sources[title] = wiki_page(title, self.cache_dir, safe_name(title) + ".json",
                                            redirects=True, missing_ok=True)
        return self.sources[title]

    def drops(self, mob):
        """The dropsline rows for a monster or reward page, as Module:Average drop value finds
        them: by page_name_sub, else by the page (mob without its #version)."""
        if mob not in self.drop_rows:
            rows = []
            root = mob.split("#")[0]
            for field, value in (("page_name_sub", mob), ("page_name", root)):
                query = "bucket('dropsline').select('drop_json').where('%s','%s').limit(500).run()" % (
                    field, value.replace("\\", "\\\\").replace("'", "\\'"))
                url = WIKI_API + "?" + urllib.parse.urlencode({"action": "bucket", "query": query, "format": "json"})
                cache_name = safe_name("drops_%s_%s" % (field, value)) + ".json"
                rows = json.loads(fetch(url, self.cache_dir, cache_name)).get("bucket") or []
                if rows or root == mob:
                    break
            self.drop_rows[mob] = rows
        return self.drop_rows[mob]

    def expand(self, text, variables=None):
        """Wikitext -> wikitext holding only Calc's templates, #expr and arithmetic: other
        templates are expanded from their source, and parameters, #vardefine/#var, #if,
        #ifeq and #switch are worked out. variables: the page's #vardefine values."""
        variables = dict(variables or {})
        parts, _ = parse_wikitext(re.sub(r"<!--.*?-->", "", text, flags=re.S))
        return self._nodes(parts[0], {}, variables, 0)

    def _nodes(self, nodes, params, variables, depth):
        return "".join(n if isinstance(n, str) else self._node(n, params, variables, depth) for n in nodes)

    def _node(self, node, params, variables, depth):
        kind, parts = node

        def ex(nodes):
            return self._nodes(nodes, params, variables, depth)

        if kind == "param":
            return self._param(parts, params, ex)
        head = ex(parts[0])
        fname, colon, first = head.partition(":")
        if colon and fname.strip().startswith("#"):
            return self._parser_function(fname.strip().lower(), first, parts, variables, ex)
        return self._call_template(head.strip().replace("_", " "), parts, variables, depth, ex)

    @staticmethod
    def _param(parts, params, ex):
        """{{{name|default}}}"""
        name = ex(parts[0]).strip()
        if name in params:
            return params[name]
        if len(parts) > 1:
            return "|".join(ex(p) for p in parts[1:])
        raise Unsupported("parameter " + name)

    def _parser_function(self, fname, first, parts, variables, ex):
        """{{#name:first|...}}. Branches are only expanded when taken (a #vardefine in the
        branch not taken mustn't run)."""
        if fname == "#vardefine":
            variables[first.strip().lower()] = ex(parts[1]).strip() if len(parts) > 1 else ""
            return ""
        if fname == "#var":
            key = first.strip().lower()
            if key in variables:
                return variables[key]
            return ex(parts[1]).strip() if len(parts) > 1 else ""
        if fname in ("#if", "#ifeq"):
            if "{" in first:
                raise Unsupported("#if on a computed value")
            if fname == "#if":
                yes, branches = first.strip() != "", parts[1:]
            else:
                yes = len(parts) > 1 and first.strip() == ex(parts[1]).strip()
                branches = parts[2:]
            if yes:
                return ex(branches[0]).strip() if branches else ""
            return ex(branches[1]).strip() if len(branches) > 1 else ""
        if fname == "#switch":
            return self._switch(first.strip(), parts[1:], ex)
        if fname == "#expr":
            return "{{#expr:%s}}" % first  # Calc works it out
        raise Unsupported(fname)

    @staticmethod
    def _switch(key, cases, ex):
        """MediaWiki's #switch: the first case whose label is the key (a bare label falls
        through to the next case's value); else "#default = ...", or a bare last parameter."""
        fall, default = False, None
        for n, case in enumerate(cases):
            left, right = split_assignment(case)
            if left is None:
                if n == len(cases) - 1:
                    default = right
                elif ex(right).strip() == key:
                    fall = True
                continue
            label = ex(left).strip()
            if fall or label == key:
                return ex(right).strip()
            if label == "#default":
                default = right
        return ex(default).strip() if default is not None else ""

    def _call_template(self, name, parts, variables, depth, ex):
        """{{Name|args}}: left in place for Calc when it's one Calc prices itself, else its
        source expanded with the arguments."""
        lname = name.lower()
        if lname in CALC_TEMPLATES:
            return "{{" + "|".join([name] + [ex(p) for p in parts[1:]]) + "}}"
        if depth > 20:
            raise Unsupported("templates nested too deep")
        args, position = {}, 0
        for p in parts[1:]:
            left, right = split_assignment(p)
            if left is None:
                position += 1
                args[str(position)] = ex(p)
            else:
                args[ex(left).strip()] = ex(right).strip()
        source = self.template_source(name)
        if source is None:
            raise Unsupported("template " + lname)
        try:
            body, _ = parse_wikitext(include_part(source))
            return self._nodes(body[0], args, variables, depth + 1)
        except Unsupported as err:
            raise Unsupported("template %s (%s)" % (lname, err))


def number_expr(text):
    """'10*9/10' -> 9.0. Plain arithmetic only."""
    text = text.strip()
    if not text or not re.fullmatch(r"[\d\s.+\-*/()]+", text):
        raise Unsupported("not a number: %r" % text[:40])
    try:
        return float(eval(text, {"__builtins__": {}}, {}))
    except Exception:
        raise Unsupported("bad number: %r" % text[:40])


def lua_table(text):
    """Reads a Lua table literal (like Module:Potion price/data) into dicts: positional
    entries at keys 1, 2, ...; values are strings, numbers (with simple arithmetic),
    booleans or tables."""
    text = re.sub(r"--\[\[.*?\]\]", "", text, flags=re.S)
    text = re.sub(r"--[^\n]*", "", text)
    tokens = re.findall(r"'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"|[A-Za-z_]\w*|\d+(?:\.\d+)?|[{}\[\]=,;+\-*/()]", text)
    pos = 0

    def peek():
        return tokens[pos] if pos < len(tokens) else None

    def take(expected=None):
        nonlocal pos
        tok = tokens[pos]
        if expected and tok != expected:
            raise ValueError("expected %s, got %s" % (expected, tok))
        pos += 1
        return tok

    def value():
        tok = peek()
        if tok == "{":
            return table()
        if tok[0] in "'\"":
            take()
            return tok[1:-1].replace("\\'", "'").replace('\\"', '"')
        if tok in ("true", "false"):
            take()
            return tok == "true"
        parts = []
        while peek() not in (",", ";", "}", None):
            parts.append(take())
        return number_expr(" ".join(parts))

    def table():
        take("{")
        t, n = {}, 0
        while peek() != "}":
            if peek() == "[":
                take("[")
                key = value()
                take("]")
                take("=")
                t[key] = value()
            elif pos + 1 < len(tokens) and re.match(r"[A-Za-z_]", peek()) and tokens[pos + 1] == "=" \
                    and peek() not in ("true", "false"):
                key = take()
                take("=")
                t[key] = value()
            else:
                n += 1
                t[n] = value()
            if peek() in (",", ";"):
                take()
        take("}")
        return t

    while peek() != "{":
        take()
    return table()


def template_parts(text):
    """'{name|a|k=v|{nested}}' -> name, positional list, named dict (raw strings)."""
    inner = text.strip()[1:-1]
    parts, depth, cur = [], 0, ""
    for ch in inner:
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
        if ch == SEP and depth == 0:
            parts.append(cur)
            cur = ""
        else:
            cur += ch
    parts.append(cur)
    name, positional, named = parts[0].strip().lower(), [], {}
    for p in parts[1:]:
        m = re.match(r"\s*([A-Za-z_][\w ]*?)\s*=(.*)$", p, re.S)
        if m and "{" not in p.split("=", 1)[0]:
            named[m.group(1).lower()] = m.group(2)
        else:
            positional.append(p)
    return name, positional, named


def tokenize(text):
    """A formula in the bucket's syntax -> tokens: numbers, + - * / ( ), "round", and whole
    templates ({GEP¦x}, nested braces and all)."""
    tokens, i = [], 0
    while i < len(text):
        ch = text[i]
        if ch.isspace():
            i += 1
        elif ch == "{":
            end = matching_single_brace(text, i)
            if end < 0:
                raise Unsupported("unbalanced braces")
            tokens.append(text[i:end + 1])
            i = end + 1
        elif ch in "+-*/()":
            tokens.append(ch)
            i += 1
        elif text.startswith("round", i):
            tokens.append("round")  # #expr's "x round n": the rounding doesn't matter here
            i += len("round")
        else:
            m = re.match(r"[\d.,]+", text[i:])
            if not m:
                raise Unsupported("text: %r" % text[i:i + 30])
            tokens.append(m.group(0).replace(",", ""))
            i += m.end()
    if not tokens:
        raise Unsupported("empty")
    return tokens


def stored_number(formula):
    """A stored formula that's only a number ("1,200"), as a float; else None."""
    if formula and re.fullmatch(r"\s*-?[\d.,]+\s*", formula):
        return float(formula.replace(",", ""))
    return None


class Calc:
    """Turns the wiki's price formulas into Linear recipes of live GE prices."""

    def __init__(self, ge_ids, potions, wiki=None):
        self.ge_ids, self.potions, self.wiki = ge_ids, potions, wiki
        Linear.choices = {}
        self.templates = {
            "cvp": self._calculated_value, "calcvalue": self._calculated_value,
            "matcost": self._component, "mcp": self._component,
            "average drop value": self._average_drop_template,
            "getotalqty": self._ge_total_qty, "getotal": self._ge_total, "gep": self._ge_price,
            "potioncost": self._potion_cost, "max": self._max, "cvexpr": self._cvexpr,
        }

    # -- prices ------------------------------------------------------------------------

    def price(self, name, lenient=False):
        """An item's live GE price as a Linear. An item with no GE id raises, so a formula
        that names one isn't silently too low; lenient: count it as 0 instead, as the wiki's
        drop table and potion modules do."""
        gid = self.ge_ids.get(norm(name))
        if gid:
            return Linear(0, {gid: 1.0})
        if lenient:
            return Linear(0)
        raise Unsupported("no GE id for " + name.strip())

    def wikitext(self, text, variables=None):
        """A formula as written on a page ({{GEP|x}}, any template) -> Linear."""
        if not self.wiki:
            raise Unsupported("no wiki access")
        return self.evaluate(to_calc(self.wiki.expand(text, variables)))

    def evaluate(self, text):
        """Arithmetic over numbers and templates: '({GEP¦A} - {GEP¦B}) / 100'."""
        tokens = tokenize(text)
        pos = 0

        def peek():
            return tokens[pos] if pos < len(tokens) else None

        def take():
            nonlocal pos
            pos += 1
            return tokens[pos - 1]

        def expr():
            total = term()
            while peek() in ("+", "-"):
                total = self.arith(total, take(), term())
            return total

        def term():
            total = factor()
            while peek() in ("*", "/"):
                total = self.arith(total, take(), factor())
            return total

        def factor():
            tok = take() if peek() is not None else None
            if tok == "-":
                return factor().times(-1)
            if tok == "(":
                inner = expr()
                if peek() != ")":
                    raise Unsupported("unbalanced parentheses")
                take()
                return inner
            if tok and tok.startswith("{"):
                return self.template(tok)
            if tok and re.fullmatch(r"\d*\.?\d+", tok):
                return Linear(float(tok))
            raise Unsupported("expected a value, got %r" % tok)

        result = expr()
        if peek() == "round":
            take()
            factor()
        if peek() is not None:
            raise Unsupported("trailing %r" % peek())
        return result

    def arith(self, a, op, b):
        if op == "+":
            return a.plus(b)
        if op == "-":
            return a.plus(b, -1)
        if op == "*":
            if b.is_const():
                return a.times(b.const)
            if a.is_const():
                return b.times(a.const)
        if op == "/" and b.is_const() and b.const:
            return a.times(1 / b.const)
        raise Unsupported("operator " + op)

    # -- templates ---------------------------------------------------------------------

    def template(self, text):
        """One template in the bucket's syntax: a Calc template from self.templates, or any
        other template expanded from its source and priced (Template:RDTValue, ...)."""
        raw = text.strip()[1:-1]
        if raw.lower().startswith("#expr:"):
            return self.evaluate(raw[len("#expr:"):])
        name, pos, named = template_parts(text)
        pos = [p for p in pos if p.strip() != ""]
        handler = self.templates.get(name)
        if handler:
            return handler(name, pos, named)
        if name not in CALC_TEMPLATES and self.wiki:
            return self.wikitext(to_wikitext(text))
        raise Unsupported("template " + name)

    def _calculated_value(self, name, pos, named):
        """{{CVP|item|mult}}: the item's stored formula (Module:Calcvalue). A stored number
        is one an editor set for an item with no formula, so it's used as it is."""
        if not pos:
            raise Unsupported(name + " without an item")
        formula = self.wiki and self.wiki.calculated_values.get(norm(pos[0].strip()))
        if not formula:
            raise Unsupported("no calculated value for " + pos[0].strip())
        mult = number_expr(pos[1].strip().lstrip("xX*")) if len(pos) > 1 else 1.0
        number = stored_number(formula)
        recipe = Linear(number) if number is not None else self.wikitext(formula)
        return recipe.times(mult)

    def _component(self, name, pos, named):
        """{{Matcost|Simple parts|raw}}, {{MCP|Clear parts|5}}: invention components."""
        if not pos:
            raise Unsupported(name + " without a component")
        mult = number_expr(pos[1]) if name == "mcp" and len(pos) > 1 else 1.0
        return Linear(comps={self.component(pos[0]): mult})

    def _average_drop_template(self, name, pos, named):
        return self.average_drop(named.get("mob") or (pos[0] if pos else ""), named)

    def _ge_total_qty(self, name, pos, named):
        """{{GETotalqty|name1=A|qty1=2|name2=B}}"""
        if any(k.startswith("mat") for k in named):
            raise Unsupported("materials")
        total, i = Linear(0), 1
        while "name%d" % i in named:
            qty = named.get("qty%d" % i, "1")
            total = total.plus(self.price(named["name%d" % i]).times(number_expr(qty) if qty.strip() else 1))
            i += 1
        return total

    def _ge_total(self, name, pos, named):
        """{{GETotal|A|B|...}}"""
        total = Linear(0)
        for p in pos:
            total = total.plus(self.price(p.strip()))
        return total

    def _ge_price(self, name, pos, named):
        """{{GEP|item|mult}}"""
        if not pos:
            raise Unsupported("GEP without an item")
        mult = number_expr(pos[1]) if len(pos) > 1 else 1.0
        return self.price(pos[0].strip()).times(mult)

    def _potion_cost(self, name, pos, named):
        """{{potioncost|Elder overload|num}}: Module:Potion price's recipe."""
        if not pos:
            raise Unsupported("potioncost without a potion")
        num = number_expr(pos[1]) if len(pos) > 1 else 1.0
        key = re.sub(r"\(\d\)", "", pos[0].lower().replace("potion", "")).replace("_", " ").strip()
        return self.potion(key).times(num)

    def _max(self, name, pos, named):
        """{{Max|0|x}}: only a floor at 0 can stay a live recipe."""
        if len(pos) != 2:
            raise Unsupported("max other than max(0, x)")
        low = self.evaluate(pos[0])
        if not low.is_const() or low.const != 0:
            raise Unsupported("max other than max(0, x)")
        inner = self.evaluate(pos[1])
        return Linear(inner.const, inner.terms, zero_floor=True, comps=inner.comps)

    def _cvexpr(self, name, pos, named):
        """{{CVexpr|a|op|b}} or {{CVexpr|op=+|a|b|...}}"""
        op = named.get("op", "").strip()
        if op == "+":
            total = Linear(0)
            for p in pos:
                total = total.plus(self.evaluate(p))
            return total
        if op:
            a, b = pos[0], pos[1]
        else:
            if len(pos) != 3:
                raise Unsupported("cvexpr shape")
            a, op, b = pos[0], pos[1].strip(), pos[2]
        return self.arith(self.evaluate(a), op, self.evaluate(b))

    # -- drop tables -------------------------------------------------------------------

    def average_drop(self, mob, named):
        """Module:Average drop value: the sum over a drop table of price x average quantity
        x rarity x rolls. Items the table marks as GE-priced get live prices (0 when not on
        the GE, as the module does); others its stored value (their alchemy value)."""
        mob = mob.strip()
        if not mob or any(k in named for k in ("category", "exclude", "alch")):
            raise Unsupported("average drop value options")
        rows = self.wiki.drops(mob) if self.wiki else []
        if not rows:
            raise Unsupported("no drops for " + mob)
        total = Linear(0)
        for row in rows:
            d = json.loads(row.get("drop_json") or "{}")
            item = d.get("Dropped item") or d.get("Dropped item from RDT")
            if not item:
                continue
            amount = average_quantity(d.get("Drop Quantity")) * drop_chance(d.get("Rarity")) * float(d.get("Rolls") or 1)
            if not amount:
                continue
            if item.lower() == "coins":
                price = Linear(1)
            elif d.get("Drop GEMW"):
                price = self.price(re.sub(r"\s+", " ", item.replace("#", " ")), lenient=True)
            else:
                price = Linear(float(d.get("Drop Value") or 0))
            total = total.plus(price.times(amount))
        return total

    # -- potions -----------------------------------------------------------------------

    def potion(self, key, depth=0):
        """Module:Potion price with no options set (no scroll, well, outfit or amulet)."""
        data = self.potions.get(key)
        if not data or depth > 10:
            raise Unsupported("potion " + key)
        total = Linear(0)
        for i in range(1, len(data["ingredients"]) + 1):
            ing = data["ingredients"][i]
            if isinstance(ing, str):
                total = total.plus(self.price(ing, lenient=True))
                continue
            qty = ing.get("qty", 1)
            if "val" in ing:
                part = Linear(ing["val"])
            elif ing.get("r"):
                part = self.potion(ing[1], depth + 1)
            else:
                part = self.price(ing[1], lenient=True)
            total = total.plus(part.times(qty))
        container = {"powerburst": "Powerburst vial", "bomb": "Bomb vial", "crystal": "Crystal flask"}.get(data.get("type"))
        if container:
            total = total.plus(self.price(container, lenient=True))
        elif data.get("type") == "combination" and data.get("basepot"):
            total = total.plus(self.potion(data["basepot"], depth + 1))
        return total

    # -- invention components ----------------------------------------------------------

    def component(self, arg):
        """An invention component (Module:Component costs): its name, with its Choice in
        Linear.choices. Raises Unsupported when no option can be priced live."""
        definitions, short_names, rows, volumes, limits = self.wiki.invention() if self.wiki else ({}, {}, {}, {}, {})
        key = arg.strip().lower()
        name = short_names.get(key) or next((n for n in definitions if n.lower() == key), None)
        if not name or name not in definitions:
            raise Unsupported("component " + arg.strip())
        if name in Linear.choices:
            if Linear.choices[name] is None:
                raise Unsupported("component " + name)
            return name
        Linear.choices[name] = None  # (a loop through its own options stops here)
        data = definitions[name]
        if name == "Junk":
            choice = Choice("min", [(Linear(1), 1)])
        elif name == "Refined components":
            choice = Choice("min", [(self.price("Junk refiner").times(1 / 20), 1)])
        else:
            method = {"avg": "avg", "traded-avg": "wavg"}.get(data.get("method"), "min")
            threshold = data.get("threshold") if method == "min" else None
            options = []
            for item in (data.get("items") or {}).values():
                d = rows.get(item)
                if not d:
                    continue
                if threshold and ((volumes.get(item) or 0) < threshold or (limits.get(item) or 0) < threshold):
                    continue
                if method == "wavg" and volumes.get(item) is None:
                    continue
                try:
                    options.append((self.per_component(name, data, item, d), volumes.get(item) or 0))
                except Unsupported:
                    continue
            if not options:
                raise Unsupported("component %s: no option priced live" % name)
            choice = Choice(method, options)
        Linear.choices[name] = choice
        return name

    def per_component(self, name, data, item, d):
        """One item's price per component as Module:Component costs works it out: the
        item's price x items per disassembly / components expected from one."""
        augmented = bool(d.get("augmented"))
        special = (d.get("special") or {}).get(name) if data.get("special") else None
        if special:
            qty = float(special.get("quantity") or 1) * (4 if augmented else 1)
            chance = special.get("chance")
            if isinstance(chance, list) and len(chance) == 2 and chance[1]:
                chance = float(chance[0]) / float(chance[1]) * qty
            elif isinstance(chance, (int, float)):
                chance = chance / 100.0 * qty
            else:
                raise Unsupported("no chance")
        else:
            weight = (d.get("materials") or {}).get(name)
            if not weight:
                raise Unsupported("no chance")
            junk_list = d.get("junk") or []
            junk = 0 if augmented else (junk_list[9] if len(junk_list) >= 10 else 0)
            qty = float(d.get("mat_quantity") or 1) * (4 if augmented else 1)
            chance = (1 - junk / 100.0) * float(weight) / float(d.get("totalweight") or 100) * qty
        if not chance:
            raise Unsupported("no chance")
        return self.item_cost(item, d).times(float(d.get("item_quantity") or 1) / chance)

    def item_cost(self, item, d):
        """An item to disassemble, priced live: its recurring cost, its stored formula, a
        GE price, or for an augmented item without a formula its item plus an augmentor.
        Unlike {{CVP}}, a stored number here is the wiki's saved guide price (the bucket's
        calcvalue), so it isn't used."""
        if d.get("recurring_cost"):
            return self.wikitext(str(d["recurring_cost"]))
        if d.get("calcvalue") is not None:
            formula = self.wiki.calculated_values.get(norm(item)) if self.wiki else None
            if formula and stored_number(formula) is None:
                return self.wikitext(formula)
            base = re.sub(r"(?i)^augmented\s+", "", item)
            if base != item and self.ge_ids.get(norm(base)):
                return self.price(base).plus(self.price("Augmentor"))
            raise Unsupported("stored value only")
        if d.get("base_cost_method") == "gemw":
            return self.price(item)
        raise Unsupported("not priced from the GE")


def average_quantity(text):
    """A drop's average quantity: "1", "2–5" (the mean), or groups "10,20" (their mean). As
    Module:Average drop value reads it; an unreadable group counts as 0."""
    qtys = []
    for group in re.split(r"\s*,\s*", str(text or "").replace(" (noted)", "")):
        ends = re.split(r"\s*[–-]\s*", group)
        try:
            qtys.append(sum(float(x) for x in ends) / len(ends))
        except ValueError:
            qtys.append(0.0)
    return sum(qtys) / len(qtys) if qtys else 0.0


def drop_chance(rarity):
    """"Always" -> 1, "1/128" -> 0.0078...; estimates like "Rare" count as 0, as in the module."""
    rarity = str(rarity or "")
    if rarity.lower() == "always":
        return 1.0
    try:
        return number_expr(rarity.replace(",", ""))
    except Unsupported:
        return 0.0


# Entries priced "value" carry a number the guide's author set, but the number is often the
# wiki evaluating a formula over its GE guide prices ({{GEP|Amulet of glory (4)}}). The bucket
# keeps only the number, so the formula is read from the page's InputNvalue / OutputNvalue.
# Plain numbers and game values (alchemy, shop prices) stay fixed; formulas Calc can follow
# (templates expanded, drop tables summed) become recipes; anything else is left unpriced.
FIXED_VALUE_TEMPLATES = {"alch", "store price"}

ValueOption = collections.namedtuple("ValueOption", "kind recipe fixed estimate reason")


def vardefines(text, into=None):
    """The #vardefine values in some wikitext, by lower-case name (added to `into`)."""
    variables = {} if into is None else into
    for _, _, inner in find_templates(text, r"#vardefine:[^|}]*"):
        name, pos, _ = template_params(inner)
        variables[name.split(":", 1)[1].strip().lower()] = pos[0] if pos else ""
    return variables


def value_formulas(wikitext):
    """({(side, name): [formula]}, variables) from each guide box's value parameters, as
    wikitext without comments, with the page's #vardefine values. side: "input"/"output"."""
    text = re.sub(r"<!--.*?-->", "", wikitext, flags=re.S)
    out = {}
    for _, _, inner in find_templates(text, r"Mmgtable(?: recurring)?"):
        params = {k.lower(): v for k, v in template_params(inner)[2].items()}
        for key, name in params.items():
            m = re.fullmatch(r"(input|output)\d+", key)
            if m and key + "value" in params:
                out.setdefault((m.group(1), norm(name)), []).append(params[key + "value"].strip())
    return out, vardefines(text)


def author_value(formulas, variables, wiki_value, calc, guide_prices):
    """(kind, recipe or None, fixed value or None, why unpriced) for a "value" entry. A
    page's tabs can give one item different formulas; the one whose guide-price estimate is
    nearest the wiki's number is this entry's (the estimate only picks; it's never written)."""
    options = []
    for f in formulas or ():
        templates = {t.strip().lower() for t in re.findall(r"\{\{\s*([^|{}]+)", f)}
        if templates <= FIXED_VALUE_TEMPLATES:
            try:
                estimate = number_expr(f) if not templates else wiki_value
            except Unsupported:
                estimate = None
            options.append(ValueOption("fixed", None, wiki_value, estimate, None))
            continue
        try:
            recipe = calc.wikitext(f, variables)
        except Unsupported as err:
            options.append(ValueOption("none", None, None, None, str(err)))
            continue
        if recipe.is_const():
            # Only game values (a drop table of untradeables at their alchemy value, say):
            # a GE item without an id would have raised.
            options.append(ValueOption("fixed", None, recipe.const, recipe.const, None))
        else:
            options.append(ValueOption("recipe", recipe, None, recipe.value(guide_prices.get), None))
    if not options:
        return "none", None, None, "formula not found on the page"
    if len(options) > 1:
        near = [o for o in options if o.estimate is not None
                and abs(o.estimate - wiki_value) <= max(2, abs(wiki_value) * 0.25)]
        if near:
            options = sorted(near, key=lambda o: abs(o.estimate - wiki_value))
        elif any(o.kind == "none" for o in options):
            options = [o for o in options if o.kind == "none"]
    best = options[0]
    return best.kind, best.recipe, best.fixed, best.reason


def matching_single_brace(text, start):
    depth = 0
    for i in range(start, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return i
    return -1


def safe_name(text):
    """A cache file name for a page title or query."""
    return re.sub(r"[^\w]+", "_", text.lower())


def wiki_page(title, cache_dir, cache_name, redirects=False, missing_ok=False):
    """A page's wikitext. missing_ok: None for a page that doesn't exist (else it raises)."""
    query = {"action": "query", "prop": "revisions", "rvprop": "content", "rvslots": "main",
             "titles": title, "format": "json", "formatversion": "2"}
    if redirects:
        query["redirects"] = "1"
    url = WIKI_API + "?" + urllib.parse.urlencode(query)
    page = json.loads(fetch(url, cache_dir, cache_name))["query"]["pages"][0]
    if missing_ok and "revisions" not in page:
        return None
    return page["revisions"][0]["slots"]["main"]["content"]


# ---------------------------------------------------------------------------------------
# Spell and prayer unlocks
# ---------------------------------------------------------------------------------------
# Guides name spells and prayers as "item" requirements (Vampyrism, Soul Split, ...). The
# plugin checks an unlock flag first when it knows one (src/unlock_flags.lua); as a backup it
# can check how the spell is unlocked: its level, the quest behind its spellbook or prayer
# book, a quest its page names, or its place in the Livid Farm's unlock order.

SKILL_NAMES = {"attack", "defence", "strength", "constitution", "ranged", "prayer", "magic", "cooking",
               "woodcutting", "fletching", "fishing", "firemaking", "crafting", "smithing", "mining", "herblore",
               "agility", "thieving", "slayer", "farming", "runecrafting", "hunter", "construction", "summoning",
               "dungeoneering", "divination", "invention", "archaeology", "necromancy"}
SPELLBOOK_QUESTS = {"ancient": "Desert Treasure", "lunar": "Lunar Diplomacy"}
PRAYER_BOOK_QUESTS = {"curses": "The Temple at Senntisten"}
LIVID_TEMPLATE = "Template:Livid Farm spells"
UNLOCK_WORDS = re.compile(r"unlock|reward|complet|learn", re.I)


def infobox_fields(wikitext):
    """The first Infobox's type and its |field = value lines (first version only)."""
    m = re.search(r"\{\{\s*Infobox (Spell|Prayer|Ability|Set)\b", wikitext, re.I)
    if not m:
        return None, {}
    end = matching_braces(wikitext, m.start())
    body = wikitext[m.start():end if end > 0 else len(wikitext)]
    fields = {}
    for line in body.split("\n"):
        f = re.match(r"\s*\|\s*([a-z_]+?)1?\s*=\s*(.*)$", line, re.I)
        if f and f.group(1).lower() not in fields:
            fields[f.group(1).lower()] = f.group(2).strip()
    return m.group(1).lower(), fields


def quest_names_in(text, quest_ids):
    """Quest names a piece of wikitext mentions: [[links]] and 'quoted' names."""
    found = []
    for name in re.findall(r"\[\[([^\]|#]+)", text) + re.findall(r"'([^']{4,60})'", text):
        if norm(name) in quest_ids and name not in found:
            found.append(name.strip())
    return found


def spell_unlock(wikitext, quest_ids, livid_order):
    """{ skill, level, quests = [ids], livid = n } for a spell or prayer page, or None when
    its unlock can't be told from the page (the plugin then can't check it)."""
    kind, f = infobox_fields(wikitext)
    if kind == "ability":
        m = re.search(r"\{\{\s*Infobox Ability", wikitext, re.I)
        lead = wikitext[matching_braces(wikitext, m.start()):].split("\n==", 1)[0] if m else ""
        if re.search(r"\bunlock|\bcodex\b|reward shop|purchas|\bbought\b", lead, re.I):
            return None  # a codex, shop or reward: needs its own flag
        req = re.search(r"requires? (?:a )?level (\d+) \[\[([^\]|]+)", lead, re.I)
        if not req or req.group(2).strip().lower() not in SKILL_NAMES:
            return None
        return {"skill": req.group(2).strip().lower(), "level": int(req.group(1)), "quests": [], "livid": None}
    if kind not in ("spell", "prayer"):
        return None
    level = number(re.sub(r"[^\d.]", "", f.get("level", "")), 0)
    if not level:
        return None
    quests = []
    if kind == "spell":
        q = SPELLBOOK_QUESTS.get(strip_wiki(f.get("spellbook", "")).lower())
    else:
        q = PRAYER_BOOK_QUESTS.get(strip_wiki(f.get("book", "")).lower())
    if q:
        quests.append(q)
    unlock = f.get("unlock", "")
    livid = None
    if unlock:
        if "livid farm" in unlock.lower():
            livid = livid_order.get(norm(f.get("name") or ""))
            if livid is None:
                return None
        else:
            named = quest_names_in(unlock, quest_ids)
            if not named:
                return None  # unlocked some other way (a reward shop, an item): can't infer
            quests += named
    else:
        # No unlock line: a quest named in an "unlocked by / reward of" sentence of the lead.
        lead = wikitext[matching_braces(wikitext, wikitext.find("{{")) + 1:].split("\n==", 1)[0] \
            if "{{" in wikitext else wikitext.split("\n==", 1)[0]
        for sentence in re.split(r"(?<=[.!?])\s", lead):
            if UNLOCK_WORDS.search(sentence):
                quests += [n for n in quest_names_in(sentence, quest_ids) if n not in quests]
    ids = []
    for q in quests:
        qid = quest_ids.get(norm(q))
        if qid is None:
            return None  # a quest we can't check: don't half-check it
        if qid not in ids:
            ids.append(qid)
    return {"skill": "magic" if kind == "spell" else "prayer", "level": int(level), "quests": ids,
            "livid": livid}


# Sets whose infobox lists alternatives or extras as if all were needed: Void knight lists
# one of its three helms plus the seal and deflector.
SET_SKIP = {"void knight equipment"}
SET_SLOTS = ("head", "cape", "neck", "ammo", "weapon", "mainhand", "offhand", "shield", "body", "legs",
             "hands", "feet", "ring", "aura", "pocket")


def set_pieces(wikitext, item_id_of):
    """[(piece name, item id)] for an outfit or equipment set page (Infobox Set), or None when
    it isn't one or a piece has no item id (the plugin then can't check it)."""
    kind, f = infobox_fields(wikitext)
    if kind != "set" or norm(strip_wiki(f.get("name", ""))) in SET_SKIP:
        return None
    pieces = []
    for slot in SET_SLOTS:
        name = strip_wiki(f.get(slot, "")).strip()
        if not name or name.lower() in ("no", "none", "n/a"):
            continue
        item_id = item_id_of(name)
        if item_id is None:
            return None
        pieces.append((name, item_id))
    return pieces or None


def livid_spell_order(cache_dir):
    """Livid Farm spells in unlock order (they must be bought in order): {norm name: 1..n}."""
    text = wiki_page(LIVID_TEMPLATE, cache_dir, "livid_spells.json")
    names = re.findall(r"\{\{StoreLine\|name=([^|}]+)", text)
    return {norm(n): i + 1 for i, n in enumerate(names)}


# ---------------------------------------------------------------------------------------
# Building the guide table
# ---------------------------------------------------------------------------------------

def number(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def build(cache_dir):
    print("Downloading money making guides...")
    rows = bucket_all("money_making_guide", ["page_name", "value", "obsolete", "json"], cache_dir, 500)
    print("  %d guides" % len(rows))

    print("Downloading GE item mapping...")
    mapping = json.loads(fetch(MAPPING_URL, cache_dir, "mapping.json"))
    ge_ids, ge_limits = {}, {}
    for item in mapping:
        ge_ids.setdefault(norm(item["name"]), item["id"])
        if item.get("limit"):
            ge_limits[item["id"]] = int(item["limit"])
    print("  %d GE items" % len(ge_ids))

    print("Downloading item infoboxes (alchemy values, stored formulas)...")
    high_alch, calculated_values = {}, {}
    for row in bucket_all("infobox_item", ["page_name", "item_name", "high_alchemy_value", "calculated_value"],
                          cache_dir):
        for key in (row.get("item_name"), row.get("page_name")):
            if not key:
                continue
            alch = row.get("high_alchemy_value")
            if isinstance(alch, (int, float)) and alch > 0:
                high_alch.setdefault(norm(key), alch)
            if row.get("calculated_value"):
                calculated_values.setdefault(norm(key), row["calculated_value"])
    print("  %d items with an alchemy value, %d with a stored formula" % (len(high_alch), len(calculated_values)))

    print("Downloading potion recipes and guide prices (to check calculated values)...")
    calc = Calc(ge_ids, lua_table(wiki_page(POTION_DATA_PAGE, cache_dir, "potion_data.json")),
                Wiki(cache_dir, calculated_values))
    guide_prices = {}  # only for checking recipes below; never written out
    for name, price in json.loads(wiki_page(GE_PRICES_PAGE, cache_dir, "geprices.json")).items():
        gid = ge_ids.get(norm(name))
        if gid and isinstance(price, (int, float)):
            guide_prices[gid] = price
    print("  %d potions, %d guide prices" % (len(calc.potions), len(guide_prices)))
    recipe_stats = {"recipes": 0, "far": 0}
    unsupported = {}
    value_stats, unsupported_values, formulas_of_page, alch_fallbacks = {}, {}, {}, set()

    print("Downloading quest ids...")
    quest_ids = {}
    for row in bucket_all("quest_id", ["page_name", "id"], cache_dir):
        ids = row.get("id") or []
        if ids:
            quest_ids.setdefault(norm(row["page_name"]), int(ids[0]))
    print("  %d quests" % len(quest_ids))

    print("Downloading item ids (untradeables)...")
    item_ids = {}
    ids_of_page = {}  # every id of an item page (its versions), for equipment slots
    for row in bucket_all("item_id", ["page_name", "id"], cache_dir):
        for raw in row.get("id") or []:
            m = re.match(r"\s*(\d+)", str(raw))
            if m:
                item_ids.setdefault(norm(row["page_name"]), int(m.group(1)))
                ids_of_page.setdefault(row["page_name"], set()).add(int(m.group(1)))
    print("  %d item pages" % len(item_ids))

    print("Downloading equipment slots...")
    slot_of_page = {}
    for row in bucket_all("infobox_bonuses", ["page_name", "equipment_slot"], cache_dir):
        slot = EQUIPMENT_SLOTS.get((row.get("equipment_slot") or "").strip().lower())
        if slot:
            slot_of_page.setdefault(row["page_name"], slot)
    slot_of_id = {}
    for page, slot in slot_of_page.items():
        for item_id in ids_of_page.get(page, ()):
            slot_of_id.setdefault(item_id, slot)
    print("  %d wearable item ids" % len(slot_of_id))

    print("Downloading guide pages (for the strategy text)...")
    pages = sorted({r["page_name"] for r in rows})
    wikitexts = {}
    for i in range(0, len(pages), 50):
        url = WIKI_API + "?" + urllib.parse.urlencode({
            "action": "query", "prop": "revisions", "rvprop": "content", "rvslots": "main",
            "titles": "|".join(pages[i:i + 50]), "format": "json", "formatversion": "2"})
        data = json.loads(fetch(url, cache_dir, "pages_%d.json" % i))
        for p in data["query"]["pages"]:
            if "revisions" in p:
                wikitexts[p["title"]] = p["revisions"][0]["slots"]["main"]["content"]
    def item_id_of(name):
        key = norm(name)
        return ge_ids.get(key) or item_ids.get(key) or item_ids.get(re.sub(r"\s*\(\d+\)$", "", key))
    strategies = {title: strategies_for_page(text, item_id_of) for title, text in wikitexts.items()}
    print("  %d pages" % len(wikitexts))

    print("Downloading boss pages...")
    targets = set()
    for row in rows:
        j = json.loads(row["json"])
        if (j.get("category") or "").lower().startswith("combat"):
            link = activity_link(j.get("activity"))
            if link:
                targets.add(link[:1].upper() + link[1:])
    targets = sorted(targets)
    bosses = {}  # link target as written -> analyze_boss result
    for i in range(0, len(targets), 50):
        url = WIKI_API + "?" + urllib.parse.urlencode({
            "action": "query", "prop": "revisions", "rvprop": "content", "rvslots": "main",
            "titles": "|".join(targets[i:i + 50]), "redirects": "1", "format": "json", "formatversion": "2"})
        data = json.loads(fetch(url, cache_dir, "bosses_%d.json" % i))
        alias = {}
        for hop in data["query"].get("normalized", []) + data["query"].get("redirects", []):
            alias[hop["from"]] = hop["to"]
        found = {}
        for p in data["query"]["pages"]:
            if "revisions" in p:
                found[p["title"]] = analyze_boss(p["revisions"][0]["slots"]["main"]["content"])
        for t in targets[i:i + 50]:
            final = t
            for _ in range(3):
                final = alias.get(final, final)
            if found.get(final):
                bosses[t] = dict(found[final], page=final)
    print("  %d monster pages, %d bosses" % (len(targets), len(bosses)))

    guides, unpriced, unknown_quests, not_items = [], set(), set(), set()
    no_strategy = 0
    mismatches = 0
    for row in rows:
        if row.get("obsolete"):
            continue
        j = json.loads(row["json"])
        prices = j.get("prices") or {}
        per_kill = bool(j.get("isperkill"))
        kph = number(prices.get("default_kph"), 0) if per_kill else None

        page = row["page_name"]
        if page not in formulas_of_page:
            formulas_of_page[page] = value_formulas(wikitexts.get(page, ""))

        def io_list(entries, side):
            out = []
            for e in entries or []:
                name = (e.get("name") or "").strip()
                if not name:
                    continue
                ptype = e.get("pricetype") or "gemw"
                entry = {
                    "name": name,
                    "qty": number(e.get("qty")),
                    "value": number(e.get("value")),  # the wiki's price, for the checks only
                    "perHour": bool(e.get("isph")),
                }
                # kind: "ge" (live price by id), "recipe" (live prices of its parts),
                # "fixed" (coins, or a number or game value the guide's author set),
                # "none" (can't price).
                if norm(name) == "coins":
                    entry["kind"] = "fixed"
                elif ptype == "value":
                    formulas, variables = formulas_of_page[page]
                    kind, recipe, fixed, reason = author_value(formulas.get((side, norm(name))), variables,
                                                               entry["value"], calc, guide_prices)
                    entry["kind"] = kind
                    value_stats[kind] = value_stats.get(kind, 0) + 1
                    if recipe:
                        entry["recipe"] = recipe
                    if fixed is not None:
                        entry["fixed"] = fixed
                    if reason:
                        unsupported_values[name] = reason
                elif ptype == "calcvalue":
                    entry["kind"], recipe = "none", None
                    try:
                        recipe = calc.evaluate(e.get("raw_value") or "")
                    except Unsupported as err:
                        unsupported[name] = str(err)
                    if recipe:
                        entry["kind"], entry["recipe"] = "recipe", recipe
                        recipe_stats["recipes"] += 1
                        check = recipe.value(guide_prices.get)
                        if abs(check - entry["value"]) > max(2, abs(entry["value"]) * 0.25):
                            recipe_stats["far"] += 1
                            if recipe_stats["far"] <= 10:
                                print("  recipe far from the wiki's value: %s  ours %.0f  wiki %.0f"
                                      % (name, check, entry["value"]))
                else:
                    entry["id"] = ge_ids.get(norm(name))
                    entry["kind"] = "ge" if entry["id"] else "none"
                    if not entry["id"]:
                        unpriced.add(name)
                # Its high alchemy value: the price when nothing live prices it (no GE id or
                # formula here, or no live GE price in the game).
                if entry["kind"] in ("ge", "none") and norm(name) != "coins":
                    entry["alch"] = high_alch.get(norm(name))
                    if entry["kind"] == "none" and entry["alch"]:
                        alch_fallbacks.add(name)
                # An item to show for it when it isn't priced as a GE item (a potion priced by its
                # ingredients, an untradeable drop): only for its icon.
                if entry["kind"] != "ge" and norm(name) != "coins":
                    key = norm(name)
                    entry["icon"] = (ge_ids.get(key) or item_ids.get(key)
                                     or item_ids.get(re.sub(r"\s*\(\d+\)$", "", key)))
                out.append(entry)
            return out

        reqs = []
        for field in ("skill", "quest", "item", "other"):
            reqs.extend(parse_reqs(j.get(field)))

        def finish(node):
            node["imp"] = importance(node.get("imp"))
            if node["t"] == "quest":
                node["id"] = quest_ids.get(norm(node["name"]))
                if node["id"] is None:
                    unknown_quests.add(node["name"])
            elif node["t"] == "item":
                key = norm(node["name"])
                node["id"] = ge_ids.get(key) or item_ids.get(key)
                node["tradeable"] = key in ge_ids
                if node["id"] is None and key != "coins":
                    not_items.add(node["name"])
            elif node["t"] == "or":
                for opt in node["opts"]:
                    finish(opt)
                    opt["imp"] = node["imp"]
            return node

        reqs = [finish(r) for r in reqs]
        def add_farm_perk(node):
            if node["t"] == "or":
                for opt in node["opts"]:
                    add_farm_perk(opt)
            elif node["t"] == "item" and node["name"].lower() == "farm totem":
                perk = farm_perk(node, row["page_name"])
                if perk:
                    node["perk"] = perk
        for r in reqs:
            add_farm_perk(r)

        cat, sub = category_of(j.get("category"))
        activity = strip_wiki(j.get("activity")) or row["page_name"].split("/", 1)[-1]
        version = strip_wiki(j.get("version")) or None
        # Tabbed pages repeat the tab's name in the activity at times; add it only once.
        name = activity
        if version and version.lower() not in activity.lower():
            name += " (" + version + ")"

        page_strategies = strategies.get(row["page_name"], {})
        strategy = page_strategies.get(version.lower() if version else None)
        if strategy is None and page_strategies:
            strategy = page_strategies.get(None) or next(iter(page_strategies.values()))
        strategy = trim_strategy(strategy or "")
        if not strategy:
            no_strategy += 1
        boss = None
        if cat == "Combat":
            link = activity_link(j.get("activity"))
            boss = bosses.get(link[:1].upper() + link[1:]) if link else None
        guide = {
            "page": row["page_name"],
            "name": name,
            "category": cat,
            "sub": sub,
            "intensity": j.get("intensity") or None,
            "members": bool(j.get("members")),
            "kph": kph,
            "recurrence": strip_wiki(j.get("recurrence")) or None,
            "minutes": number(j.get("time"), 0) or None,
            "wikiValue": number(row.get("value") or prices.get("default_value") or prices.get("value")),
            "inputs": io_list(j.get("inputs"), "input"),
            "outputs": io_list(j.get("outputs"), "output"),
            "reqs": reqs,
            "strategy": strategy,
            "group": group_size(name, strategy, boss),
            "boss": boss,
        }

        # The plugin recomputes profit from these numbers; check that with the wiki's own
        # prices it lands on the wiki's own total, so the formula stays in step.
        if abs(compute_value(guide) - guide["wikiValue"]) > max(2, abs(guide["wikiValue"]) * 0.001):
            mismatches += 1
            if mismatches <= 10:
                print("  value check differs: %s  ours %.0f  wiki %.0f"
                      % (guide["name"], compute_value(guide), guide["wikiValue"]))
        guides.append(guide)

    guides.sort(key=lambda g: g["name"].lower())
    print("Built %d guides (%d value mismatches, %d without strategy text)" % (len(guides), mismatches, no_strategy))

    print("Downloading spell and prayer pages (unlock backups)...")
    livid_order = livid_spell_order(cache_dir)
    nodes = {}
    def collect(node):
        if node["t"] == "or":
            for opt in node["opts"]:
                collect(opt)
        elif node["t"] == "item" and node.get("id") is None:
            nodes.setdefault(node["name"].split("#", 1)[0].strip(), []).append(node)
    for g in guides:
        for r in g["reqs"]:
            collect(r)
    titles = sorted(nodes)
    unlocks, sets = {}, {}
    for i in range(0, len(titles), 50):
        url = WIKI_API + "?" + urllib.parse.urlencode({
            "action": "query", "prop": "revisions", "rvprop": "content", "rvslots": "main",
            "titles": "|".join(titles[i:i + 50]), "format": "json", "formatversion": "2",
            "redirects": "1"})
        data = json.loads(fetch(url, cache_dir, "unlock_pages_%d.json" % i))
        alias = {}
        for key in ("normalized", "redirects"):
            for r in data["query"].get(key, []):
                alias[r["to"]] = alias.get(r["from"], r["from"])
        for page in data["query"]["pages"]:
            if "revisions" not in page:
                continue
            text = page["revisions"][0]["slots"]["main"]["content"]
            title = page["title"]
            while title in alias and title not in nodes:
                title = alias[title]
            spec = spell_unlock(text, quest_ids, livid_order)
            if spec:
                unlocks[title] = spec
            pieces = set_pieces(text, lambda n: ge_ids.get(norm(n)) or item_ids.get(norm(n)))
            if pieces:
                sets[title] = pieces
    for name, spec in unlocks.items():
        for node in nodes.get(name, []):
            node["unlock"] = spec
    for name, pieces in sets.items():
        for node in nodes.get(name, []):
            node["set"] = pieces
    print("Downloading requirement icon files (sprite ids)...")
    file_nodes = {}
    def collect_files(node):
        if node["t"] == "or":
            for opt in node["opts"]:
                collect_files(opt)
        elif node.get("file") and not (node["t"] == "item" and node.get("id")):
            file_nodes.setdefault(node["file"], []).append(node)
    for g in guides:
        for r in g["reqs"]:
            collect_files(r)
    files = sorted(file_nodes)
    sprite_ids = {}
    for i in range(0, len(files), 50):
        url = WIKI_API + "?" + urllib.parse.urlencode({
            "action": "query", "prop": "revisions", "rvprop": "content", "rvslots": "main",
            "titles": "|".join("File:" + f for f in files[i:i + 50]), "format": "json", "formatversion": "2",
            "redirects": "1"})
        data = json.loads(fetch(url, cache_dir, "reqfiles_%d.json" % i))
        alias = {}
        for key in ("normalized", "redirects"):
            for r in data["query"].get(key, []):
                alias[r["to"]] = alias.get(r["from"], r["from"])
        for page in data["query"]["pages"]:
            if "revisions" not in page:
                continue
            text = page["revisions"][0]["slots"]["main"]["content"]
            # "{{Ability license|Dive|id=23714}}": a sprite id, except inventory images, whose
            # id is an item's; scenery, NPC and model images aren't icons.
            m = re.search(r"\{\{\s*([\w ]*?)\s*licen[cs]e\s*\|[^{}]*?\bid\s*=\s*(\d+)", text, re.I)
            kind = m.group(1).strip().lower() if m else ""
            if m and kind in ("sprite", "spell", "ability", "achievement", "prayer", "interface", "inventory"):
                title = page["title"]
                while title in alias and title.split(":", 1)[-1] not in file_nodes:
                    title = alias[title]
                sprite_ids[title.split(":", 1)[-1]] = ("item" if kind == "inventory" else "sprite", int(m.group(2)))
    with_icon = 0
    for name, nodes in file_nodes.items():
        key = name if name in sprite_ids else name.replace("_", " ")
        if key in sprite_ids:
            kind, value = sprite_ids[key]
            for node in nodes:
                node["iconItem" if kind == "item" else "icon"] = value
                with_icon += 1
    print("  %d icon files, %d with a sprite id (%d requirements)" % (len(files), len(sprite_ids), with_icon))
    print("  %d outfits and sets checked piece by piece: %s" % (
        len(sets), ", ".join(sorted(sets)[:20]) + (" ..." if len(sets) > 20 else "")))
    print("  %d spells and prayers with an unlock backup (%d of them Livid Farm): %s" % (
        len(unlocks), sum(1 for u in unlocks.values() if u["livid"]),
        ", ".join(sorted(unlocks)[:20]) + (" ..." if len(unlocks) > 20 else "")))
    sizes = {}
    for g in guides:
        sizes[g["group"]] = sizes.get(g["group"], 0) + 1
    print("  group size: %s" % ", ".join("%s %d" % kv for kv in sorted(sizes.items())))
    print("  %d calculated values turned into recipes (%d far from the wiki's value, from price moves "
          "since the guide was saved or a recipe mistake)" % (recipe_stats["recipes"], recipe_stats["far"]))
    if unsupported:
        print("  %d calculated values it can't follow (unpriced): %s" % (len(unsupported), "; ".join(
            "%s (%s)" % kv for kv in sorted(unsupported.items())[:15])))
    if alch_fallbacks:
        print("  %d names priced at their high alchemy value (nothing live prices them): %s" % (
            len(alch_fallbacks), ", ".join(sorted(alch_fallbacks)[:15]) + (" ..." if len(alch_fallbacks) > 15 else "")))
    print("  values the guides set: %s" % ", ".join("%s %d" % kv for kv in sorted(value_stats.items())))
    if unsupported_values:
        print("  %d set values it can't follow (unpriced): %s" % (len(unsupported_values), "; ".join(
            "%s (%s)" % kv for kv in sorted(unsupported_values.items())[:15])))
    if unpriced:
        print("  %d input/output names not on the GE (unpriced): %s"
              % (len(unpriced), ", ".join(sorted(unpriced)[:15]) + (" ..." if len(unpriced) > 15 else "")))
    if unknown_quests:
        print("  %d quest names without a quest id (shown, not checked): %s"
              % (len(unknown_quests), ", ".join(sorted(unknown_quests)[:15]) + (" ..." if len(unknown_quests) > 15 else "")))
    if not_items:
        print("  %d 'item' requirements that aren't items (shown, not checked): %s"
              % (len(not_items), ", ".join(sorted(not_items)[:15]) + (" ..." if len(not_items) > 15 else "")))
    # GE buy limits (per 4 hours) for every input; they rarely change.
    limits = {}
    for g in guides:
        for e in g["inputs"]:
            if e["kind"] == "ge" and e["id"] in ge_limits:
                limits[e["id"]] = ge_limits[e["id"]]
    print("  %d buy limits" % len(limits))
    # Equipment slots for the items guides ask for (the bank tab puts them in a worn-equipment
    # grid when the wiki gives no gear setup).
    slots = {}

    def add_slots(node):
        if node["t"] == "or":
            for opt in node["opts"]:
                add_slots(opt)
        elif node["t"] == "item":
            for item_id in [node.get("id")] + [i for _, i in node.get("set") or []]:
                if item_id in slot_of_id:
                    slots[item_id] = slot_of_id[item_id]
    for g in guides:
        for r in g["reqs"]:
            add_slots(r)
    print("  %d equipment slots for required items" % len(slots))
    return guides, limits, slots


def compute_value(guide):
    """Profit with the wiki's stored prices. Mirrors src/profit.lua."""
    each, hourly = 0.0, 0.0
    for sign, entries in ((1, guide["outputs"]), (-1, guide["inputs"])):
        for e in entries:
            amount = sign * e["qty"] * e["value"]
            if guide["kph"] is not None and not e["perHour"]:
                each += amount
            else:
                hourly += amount
    return each * guide["kph"] + hourly if guide["kph"] is not None else hourly


# ---------------------------------------------------------------------------------------
# Writing Lua
# ---------------------------------------------------------------------------------------

def lua_str(s):
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'


def lua_num(n):
    if n is None:
        return "nil"
    if float(n).is_integer():
        return str(int(n))
    return repr(float(n))  # full precision: drop rates can be tiny


def to_lua(value):
    """A JSON-style value (dict, list, string, number, bool, None) as a Lua literal."""
    if value is None:
        return "nil"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return lua_str(value)
    if isinstance(value, (int, float)):
        return lua_num(value)
    if isinstance(value, dict):
        return "{" + ",".join("%s=%s" % (k, to_lua(v)) for k, v in value.items()) + "}"
    return "{" + ",".join(to_lua(v) for v in value) + "}"


# ---------------------------------------------------------------------------------------
# The data's shape
# ---------------------------------------------------------------------------------------
# These *_json functions are the one place that decides what's written for each guide.
# write_json writes them as they are (guide updates: tools/build_updates.py, read back by
# src/updates.lua); write_lua renders the same objects as src/guides_data.lua's tables.
#   recipe  { c = constant, z = floored at 0, k = [component, amount, ...], w = weight
#            (a component option's trade volume), p = [geId, amount, ...] }
#   entry   { n = name, q = qty, f = fixedPrice, g = geId, h = perHour, r = recipe,
#            i = iconId, a = highAlch } (in Lua: positional, in IO_FIELDS order)

IO_FIELDS = ("n", "q", "f", "g", "h", "r", "i", "a")


def recipe_json(recipe, weight=None):
    out = {}
    if recipe.const:
        out["c"] = recipe.const
    if recipe.zero_floor:
        out["z"] = True
    comps = [x for n, a in sorted(recipe.comps.items()) if a for x in (n, a)]
    if comps:
        out["k"] = comps
    if weight:
        out["w"] = weight
    parts = [x for gid, a in sorted(recipe.terms.items()) if a for x in (gid, a)]
    if parts:
        out["p"] = parts
    return out


def component_json(choice):
    """{ m = method, o = [option recipe, ...] }; only "wavg" options carry their weight."""
    return {"m": choice.method,
            "o": [recipe_json(o, w if choice.method == "wavg" else None) for o, w in choice.options]}


def io_json(e):
    kind = e["kind"]
    out = {"n": e["name"], "q": e["qty"]}
    if kind == "fixed":
        out["f"] = e.get("fixed", e["value"])
    if kind == "ge":
        out["g"] = e["id"]
    if e["perHour"]:
        out["h"] = True
    if kind == "recipe":
        out["r"] = recipe_json(e["recipe"])
    if e.get("icon"):
        out["i"] = e["icon"]
    if e.get("alch"):
        out["a"] = e["alch"]
    return out


def req_json(r):
    out = {"t": r["t"], "imp": r["imp"]}
    for key in ("note", "icon", "iconItem"):
        if r.get(key):
            out[key] = r[key]
    if r.get("perk"):
        out["perk"] = {"species": r["perk"]["species"], "tier": r["perk"]["tier"]}
    if r["t"] == "skill":
        out.update(skill=r["skill"], level=r["level"])
    elif r["t"] == "quest":
        out["name"] = r["name"]
        if r["id"] is not None:
            out["id"] = r["id"]
    elif r["t"] == "item":
        out.update(name=r["name"], tradeable=bool(r["tradeable"]))
        if r["id"] is not None:
            out["id"] = r["id"]
        if r["num"] is not None:
            out["num"] = r["num"]
        u = r.get("unlock")
        if u:
            out["unlock"] = {"skill": u["skill"], "level": u["level"], "quests": list(u["quests"])}
            if u["livid"]:
                out["unlock"]["livid"] = u["livid"]
        if r.get("set"):
            out["set"] = [[i, n] for n, i in r["set"]]
    else:
        out["opts"] = [req_json(o) for o in r["opts"]]
    return out


def guide_json(g):
    out = {"page": g["page"], "name": g["name"], "category": g["category"]}
    for key in ("sub", "intensity"):
        if g[key]:
            out[key] = g[key]
    out["members"] = bool(g["members"])
    if g["kph"] is not None:
        out["kph"] = g["kph"]
    for key in ("recurrence", "minutes"):
        if g[key]:
            out[key] = g[key]
    out["group"] = g["group"]
    if g["strategy"]:
        out["strategy"] = g["strategy"]
    if g["boss"]:
        out["boss"] = g["boss"]["page"]
        if g["boss"]["intro"]:
            out["bossIntro"] = g["boss"]["intro"]
    out["inputs"] = [io_json(e) for e in g["inputs"]]
    out["outputs"] = [io_json(e) for e in g["outputs"]]
    out["reqs"] = [req_json(r) for r in g["reqs"]]
    return out


def guide_keys(guides):
    """Each guide's update key, in order: page~~name, plus ~~2, ~~3, ... for later guides with
    the same page and name (src/updates.lua's guideKeys works them out the same way)."""
    seen, keys = {}, []
    for g in guides:
        base = g["page"] + "~~" + g["name"]
        seen[base] = seen.get(base, 0) + 1
        keys.append(base if seen[base] == 1 else "%s~~%d" % (base, seen[base]))
    return keys


def used_components(guides):
    """The components the written recipes use, with their Choices, and the components those
    components' options use in turn."""
    names = set()
    todo = [e["recipe"] for g in guides for e in g["inputs"] + g["outputs"] if e["kind"] == "recipe"]
    while todo:
        for n, a in todo.pop().comps.items():
            if a and n not in names:
                names.add(n)
                todo.extend(option for option, _ in Linear.choices[n].options)
    return {n: Linear.choices[n] for n in sorted(names)}


def dumps(obj):
    """JSON as the data and its updates are written (build_updates.py compares this text)."""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def write_json(guides, limits, slots, components, path):
    keys = guide_keys(guides)
    data = {
        "guides": dict(zip(keys, (guide_json(g) for g in guides))),
        "order": keys,
        "components": {n: component_json(c) for n, c in components.items()},
        "limits": {str(k): v for k, v in sorted(limits.items())},
        "slots": {str(k): v for k, v in sorted(slots.items())},
    }
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(dumps(data))
    print("Wrote %s (%d KB)" % (os.path.normpath(path), os.path.getsize(path) // 1024))


# Lua: the same objects, recipes with their GE pairs as the array part and entries positional.

def lua_recipe(r):
    parts = ["%s=%s" % (k, to_lua(r[k])) for k in ("c", "z", "k", "w") if k in r]
    return "{" + ",".join(parts + [lua_num(x) for x in r.get("p", [])]) + "}"


def lua_io(e):
    fields = []
    for key in IO_FIELDS:
        value = e.get(key)
        if key == "h":
            fields.append("true" if value else "false")
        elif key == "r":
            fields.append(lua_recipe(value) if value else "nil")
        else:
            fields.append(to_lua(value))
    while fields[-1] == "nil":
        fields.pop()
    return "{" + ",".join(fields) + "}"


def lua_guide(g, text_index):
    fields = []
    for key, value in g.items():
        if key in ("strategy", "bossIntro"):
            fields.append("%s=%d" % (key, text_index[value]))
        elif key in ("inputs", "outputs"):
            fields.append("%s={%s}" % (key, ",".join(lua_io(e) for e in value)))
        else:
            fields.append("%s=%s" % (key, to_lua(value)))
    return "{" + ",".join(fields) + "}"


def write_lua(guides, limits, slots, components, path):
    today = datetime.date.today().isoformat()
    lines = [
        "-- GENERATED by tools/build_data.py from the RuneScape Wiki's money making guides",
        "-- (https://runescape.wiki/w/Money_making_guide, CC BY-NC-SA 3.0). Don't edit by hand:",
        "-- run  python tools/build_data.py  to refresh it.",
        "--",
        "-- inputs/outputs entries: { name, qty, fixedPrice, geId, perHour, recipe, iconId, highAlch }",
        "--   qty is per kill/action when the guide has kph and perHour is false, else per hour",
        "--   (per run for recurring guides). Priced by one of: geId (its live GE price);",
        "--   recipe { c = constant, z = floored at 0, k, geId, amount, ... } (live prices of its",
        "--   parts, from the wiki's formula); fixedPrice (coins, or a number or game value",
        "--   like an alchemy price that the guide set; never a GE guide price). With",
        "--   none of them, or no live price for its geId, highAlch (its high alchemy value)",
        "--   prices it; without that either it can't be priced.",
        "--   A recipe's k = { component, amount, ... } adds invention components, priced from",
        "--   `components`: { m = \"min\" | \"avg\" | \"wavg\", option recipes (w = trade volume) }:",
        "--   the cheapest option, their mean, or their mean weighted by w (Module:Component costs).",
        "-- strategy: index into `strategies` (tabs of one page often share their text).",
        "-- boss: the boss's wiki page, for boss guides; bossIntro: its introduction (in `strategies`).",
        "-- group: \"solo\", \"group\" or \"either\", guessed from the name and text.",
        "return {",
        "generated = %s," % lua_str(today),
    ]
    texts, index = [], {}
    for g in guides:
        for text in (g["strategy"], g["boss"] and g["boss"]["intro"]):
            if text and text not in index:
                texts.append(text)
                index[text] = len(texts)
    lines.append("-- Equipment slots (src/guide_view.lua's names) of the items the guides require, by id.")
    lines.append("slots = {" + ",".join("[%d]=%s" % (k, lua_str(v)) for k, v in sorted(slots.items())) + "},")
    lines.append("-- GE buy limits per 4 hours, by item id, for the guides' inputs.")
    lines.append("limits = {" + ",".join("[%d]=%d" % kv for kv in sorted(limits.items())) + "},")
    lines.append("-- Invention components the recipes use: each item to disassemble, as its price per component.")
    lines.append("components = {")
    for name, choice in components.items():
        c = component_json(choice)
        lines.append("[%s]={m=%s,%s}," % (lua_str(name), lua_str(c["m"]), ",".join(lua_recipe(o) for o in c["o"])))
    lines.append("},")
    lines.append("strategies = {")
    lines.extend(lua_str(t) + "," for t in texts)
    lines += ["},", "guides = {"]
    for g in guides:
        lines.append(lua_guide(guide_json(g), index) + ",")
    lines += ["},", "}", ""]
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines))
    print("Wrote %s (%d KB)" % (os.path.normpath(path), os.path.getsize(path) // 1024))


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--cache", help="folder to keep downloads in and reuse")
    ap.add_argument("--out", default=OUT_PATH)
    ap.add_argument("--json-out", help="also write the data as JSON (for tools/build_updates.py): "
                                        "the shipped data as a release's base, or a fresh build to compare")
    args = ap.parse_args()
    guides, limits, slots = build(args.cache)
    components = used_components(guides)
    print("  %d invention components priced live: %s" % (len(components), ", ".join(components)))
    write_lua(guides, limits, slots, components, args.out)
    if args.json_out:
        write_json(guides, limits, slots, components, args.json_out)


if __name__ == "__main__":
    sys.exit(main())
