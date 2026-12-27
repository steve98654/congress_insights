"""Build the roster of the incoming 120th Congress (sworn in January 3, 2027): who holds every seat.

  python scripts/build_congress_120.py          rebuild from the saved Wikipedia snapshot
  python scripts/build_congress_120.py --fetch  refresh the snapshot from Wikipedia first

One row per seat: 100 Senate seats, 435 House districts and 6 non-voting House seats. Each row gives the
state, the district (House) or class (Senate), the member, party, whether they are new to that chamber
(Ballotpedia's definition: serving in it for the first time) and, for sitting members, their bioguide id
and current Washington office. Members are matched to unitedstates/congress-legislators by Wikipedia
article title, which that dataset records for every legislator.

Sources: the "Members" section of https://en.wikipedia.org/wiki/120th_United_States_Congress (saved in
data/sources/wikipedia-120th-congress.wikitext) and congress-legislators (current + historical).
Writes data/congress_120.json and data/congress_120.csv.
"""

import argparse
import csv
import datetime
import json
import re
import sys

import unicodedata
import xml.etree.ElementTree as ET

import requests
import yaml

from common import DATA, SOURCES

WIKI_TITLE = "120th_United_States_Congress"
WIKI_URL = f"https://en.wikipedia.org/wiki/{WIKI_TITLE}"
SNAPSHOT = SOURCES / "wikipedia-120th-congress.wikitext"
LEGISLATOR_BASE = "https://raw.githubusercontent.com/unitedstates/congress-legislators/main/"
HEADERS = {"User-Agent": "congress-insights/1.0 (research; github.com/steve98654/congress_insights)"}
# Senate chamber desks as of the end of the 119th Congress (senate.gov "Seating Plans", plan 11902e,
# Dec 15, 2026 to present). The 120th Congress plan is drawn up after January 3; new senators get desks then.
DESKS = SOURCES / "senate-desks-119-2e.xml"
DESKS_URL = ("https://www.senate.gov/art-artifacts/decorative-art/furniture/senate-chamber-desks/"
             "xml/floorplans/119_2e_red.xml")
DESKS_PAGE = "https://www.senate.gov/art-artifacts/decorative-art/furniture/senate-chamber-desks/chambermap.htm"
OUT_JSON = DATA / "congress_120.json"
OUT_CSV = DATA / "congress_120.csv"

STATES = {
    "Alabama": "AL", "Alaska": "AK", "Arizona": "AZ", "Arkansas": "AR", "California": "CA", "Colorado": "CO",
    "Connecticut": "CT", "Delaware": "DE", "Florida": "FL", "Georgia": "GA", "Hawaii": "HI", "Idaho": "ID",
    "Illinois": "IL", "Indiana": "IN", "Iowa": "IA", "Kansas": "KS", "Kentucky": "KY", "Louisiana": "LA",
    "Maine": "ME", "Maryland": "MD", "Massachusetts": "MA", "Michigan": "MI", "Minnesota": "MN",
    "Mississippi": "MS", "Missouri": "MO", "Montana": "MT", "Nebraska": "NE", "Nevada": "NV",
    "New Hampshire": "NH", "New Jersey": "NJ", "New Mexico": "NM", "New York": "NY", "North Carolina": "NC",
    "North Dakota": "ND", "Ohio": "OH", "Oklahoma": "OK", "Oregon": "OR", "Pennsylvania": "PA",
    "Rhode Island": "RI", "South Carolina": "SC", "South Dakota": "SD", "Tennessee": "TN", "Texas": "TX",
    "Utah": "UT", "Vermont": "VT", "Virginia": "VA", "Washington": "WA", "West Virginia": "WV",
    "Wisconsin": "WI", "Wyoming": "WY", "American Samoa": "AS", "District of Columbia": "DC", "Guam": "GU",
    "Northern Mariana Islands": "MP", "Puerto Rico": "PR", "United States Virgin Islands": "VI",
}
PARTIES = {"D": "Democratic", "DFL": "Democratic", "R": "Republican", "I": "Independent", "PPD/D": "Democratic"}
NEXT_ELECTION = {1: 2030, 2: 2032, 3: 2028}

LINK = re.compile(r"\[\[([^\]|]+)(?:\|([^\]]+))?\]\]")
REF = re.compile(r"<ref[^>]*/>|<ref[^>]*>.*?</ref>", re.S)
URL = re.compile(r"\|\s*url\s*=\s*(\S+?)\s*(?:\||}})")
SMALL = re.compile(r"\{\{small\|\(?([^}]*?)\)?\}\}")
PARTY_TAG = re.compile(r"\(([A-Z/]+)\)")


def fetch_snapshot():
    r = requests.get("https://en.wikipedia.org/w/index.php", params={"title": WIKI_TITLE, "action": "raw"},
                     headers=HEADERS, timeout=60)
    r.raise_for_status()
    if "== Members ==" not in r.text:
        sys.exit("Wikipedia page has no Members section; snapshot not replaced.")
    SNAPSHOT.write_text(r.text)
    print(f"snapshot: {SNAPSHOT.name} ({len(r.text):,} chars)")


ELECTION_DAY = "2026-11-03"


def title_key(title):
    """Wikipedia title without accents, underscores or case, so "Giménez" matches "Gimenez"."""
    t = unicodedata.normalize("NFKD", title.replace("_", " "))
    return "".join(c for c in t if not unicodedata.combining(c)).casefold().strip()


def load_legislators():
    """Wikipedia title -> legislator record, current members first so they win any clash."""
    by_title = {}
    for name, current in (("legislators-historical.yaml", False), ("legislators-current.yaml", True)):
        r = requests.get(LEGISLATOR_BASE + name, headers=HEADERS, timeout=120)
        r.raise_for_status()
        for p in yaml.safe_load(r.text):
            title = p["id"].get("wikipedia")
            if title:
                by_title[title_key(title)] = (p, current)
    return by_title


def strip_notes(text):
    """Text of {{efn|...}} notes in a line, without nested templates' markup."""
    notes = []
    for m in re.finditer(r"\{\{efn\|", text):
        depth, i = 1, m.end()
        while i < len(text) and depth:
            if text.startswith("{{", i):
                depth, i = depth + 1, i + 2
            elif text.startswith("}}", i):
                depth, i = depth - 1, i + 2
            else:
                i += 1
        body = text[m.end():i - 2]
        if body.startswith("name="):
            body = body.split("|", 1)[1] if "|" in body else ""
        body = LINK.sub(lambda l: l.group(2) or l.group(1), body)
        body = re.sub(r"\{\{ushr\|([^|}]+)\|([^|}]+)[^}]*\}\}",
                      lambda u: f"{STATES.get(u.group(1), u.group(1))}-{u.group(2).zfill(2) if u.group(2).isdigit() else u.group(2)}",
                      body)
        body = re.sub(r"\{\{[^{}]*\}\}", "", body).strip()
        if body and "affiliate of the" not in body:  # skip the generic DFL footnote
            notes.append(body)
    return notes


def parse_entry(line):
    """Member name, Wikipedia title, party, notes and first cited URL from one roster line."""
    source = (URL.search(line) or [None, None])[1]
    clean = REF.sub("", line)
    notes = strip_notes(clean)
    small = SMALL.search(clean)
    links = [m for m in LINK.finditer(clean) if not m.group(1).startswith(("File:", "List of"))]
    if "''Vacant''" in clean or not links:
        return {"name": None, "title": None, "party": None, "when": small.group(1) if small else None,
                "notes": notes, "source": source}
    m = links[-1] if clean.lstrip(":").lstrip().startswith("{{ushr") and "}}:" in clean else links[0]
    after = clean[m.end():]
    party = PARTY_TAG.search(after)
    return {"name": (m.group(2) or m.group(1)).strip(), "title": m.group(1).strip(),
            "party_code": party.group(1) if party else None, "when": small.group(1) if small else None,
            "notes": notes, "source": source}


def parse(text):
    members = text.split("== Members ==", 1)[1].split("==Changes in membership==", 1)[0]
    senate, house = members.split("===Representatives===", 1)
    seats = []

    state = None
    for line in senate.splitlines():
        h = re.match(r"^====\s*\[\[List of United States senators from [^|]+\|([^\]]+)\]\]\s*====", line)
        if h:
            state = h.group(1)
            continue
        m = re.match(r"^:\s*(?:\{\{Party stripe\|[^}]*\}\})*\s*([123])\.\s", line)
        if m:
            seats.append({"chamber": "Senate", "state": state, "senate_class": int(m.group(1)),
                          **parse_entry(line), "successor": None})
        elif line.startswith("::") and seats:
            seats[-1]["successor"] = parse_entry(line)

    for line in house.splitlines():
        m = re.match(r"^:\s*(?:\{\{Party stripe\|[^}]*\}\})*\{\{ushr\|([^|]+)\|([^|}]+)\|[^}]*\}\}", line)
        if m:
            seats.append({"chamber": "House", "state": m.group(1), "district": m.group(2),
                          **parse_entry(line), "successor": None})
        elif line.startswith("::") and seats:
            seats[-1]["successor"] = parse_entry(line)
    return seats


def load_desks():
    """(state, surname) -> desk number, row (1 = front) and party side, from the senate.gov seating plan.

    Keyed by name rather than the plan's bioguide links, which have errors (Hickenlooper's desk links to
    Ossoff's bioguide page in plan 11902e)."""
    desks = {}
    for side in ET.parse(DESKS).getroot().iter("side"):
        parties = [seat.findtext("politics") for seat in side.iter("seat")]
        label = "Republican side" if parties.count("R") > len(parties) / 2 else "Democratic side"
        for row in side.iter("row"):
            for seat in row.iter("seat"):
                name, state = seat.findtext("sName") or "", seat.findtext("sState")
                if name:
                    desks[(state, title_key(name.split(",")[0]))] = {"desk": int(seat.get("id")), "row": int(row.get("rownum")), "side": label}
    return desks


def chamber_of(term):
    return "Senate" if term["type"] == "sen" else "House"


def describe_service(person, chamber, current):
    """(new_to_chamber, prior service text, bioguide, dc_office) from a congress-legislators record."""
    if not person:
        return True, None, None, None
    terms = person["terms"]
    bioguide = person["id"]["bioguide"]
    last = terms[-1]
    same = [t for t in terms if chamber_of(t) == chamber]
    before = [t for t in same if t["start"] < ELECTION_DAY]  # sworn in after the election still counts as new
    other = [t for t in terms if chamber_of(t) != chamber]
    office = last.get("office") if current and chamber_of(last) == chamber else None
    if current and chamber_of(last) == chamber and before:
        return False, f"Sitting member since {same[0]['start'][:4]}", bioguide, office
    if current and chamber_of(last) == chamber:
        text = f"Sworn in {last['start']} after a special election or appointment"
        if other:
            text += f"; previously in the {chamber_of(other[-1])} ({other[0]['start'][:4]}–{other[-1]['end'][:4]})"
        return True, text, bioguide, office
    parts = []
    if current:
        parts.append(f"Sitting {'senator' if last['type'] == 'sen' else 'representative'} ({last['state']}"
                     + (f"-{last['district'] or 'AL'}" if last["type"] == "rep" else "") + ")")
    if before:
        parts.append(f"Former member of the {chamber} ({same[0]['start'][:4]}–{same[-1]['end'][:4]})")
    elif other and not current:
        parts.append(f"Former member of the {chamber_of(other[-1])} ({other[0]['start'][:4]}–{other[-1]['end'][:4]})")
    return not before, "; ".join(parts) or None, bioguide, office


def build(seats, legislators, desks):
    rows = []
    for s in seats:
        code = STATES[s["state"]]
        chamber = s["chamber"]
        person, current = legislators.get(title_key(s["title"]), (None, False)) if s["title"] else (None, False)
        new, prior, bioguide, office = describe_service(person, chamber, current)
        if chamber == "Senate":
            seat = f"{code} Senate class {s['senate_class']}"
            district = None
        else:
            district = "AL" if s["district"] in ("AL", "At-large") else int(s["district"])
            seat = f"{code}-{district:02d}" if district != "AL" else f"{code}-AL"
        notes = list(s["notes"])
        if s.get("when"):
            notes.insert(0, s["when"][0].upper() + s["when"][1:] + ".")
        succ = s.get("successor")
        row = {
            "chamber": chamber,
            "state": s["state"],
            "state_code": code,
            "district": district,
            "senate_class": s.get("senate_class"),
            "seat": seat,
            "voting": not (chamber == "House" and code in ("AS", "DC", "GU", "MP", "PR", "VI")),
            "name": s["name"],
            "party": PARTIES.get(s.get("party_code"), s.get("party_code")),
            "party_code": s.get("party_code"),
            "new_member": new if s["name"] else None,
            "prior_service": prior,
            "bioguide": bioguide,
            "dc_office": office,
            "senate_desk_119": None,
            "next_election": NEXT_ELECTION[s["senate_class"]] if chamber == "Senate" else 2028,
            "notes": " ".join(notes) or None,
            "successor": None,
            "wikipedia": f"https://en.wikipedia.org/wiki/{s['title'].replace(' ', '_')}" if s["title"] else None,
            "source": s["source"] or WIKI_URL,
        }
        desk_key = (code, title_key(person["name"]["last"])) if person else None
        if chamber == "Senate" and not new and desk_key in desks:
            d = desks[desk_key]
            row["senate_desk_119"] = f"Desk {d['desk']}, row {d['row']}, {d['side']}"
        if succ:
            row["successor"] = (f"{succ['name']} ({succ['party_code']})" if succ["name"] else "Vacant") + \
                (f", {succ['when']}" if succ.get("when") else "")
            if succ.get("source"):
                row["successor_source"] = succ["source"]
        rows.append(row)
    return rows


def check(rows):
    senate = [r for r in rows if r["chamber"] == "Senate"]
    house = [r for r in rows if r["chamber"] == "House" and r["voting"]]
    delegates = [r for r in rows if r["chamber"] == "House" and not r["voting"]]
    problems = []
    if len(senate) != 100:
        problems.append(f"{len(senate)} Senate seats, expected 100")
    if len(house) != 435:
        problems.append(f"{len(house)} House seats, expected 435")
    if len(delegates) != 6:
        problems.append(f"{len(delegates)} non-voting seats, expected 6")
    for code in {r["state_code"] for r in senate}:
        n = sum(1 for r in senate if r["state_code"] == code)
        if n != 2:
            problems.append(f"{code} has {n} senators")
    seen = set()
    for r in rows:
        if r["seat"] in seen:
            problems.append(f"duplicate seat {r['seat']}")
        seen.add(r["seat"])
        if not r["name"]:
            problems.append(f"{r['seat']} has no member")
        if r["name"] and not r["party"]:
            problems.append(f"{r['seat']} {r['name']} has no party")
    return problems


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--fetch", action="store_true", help="refresh the Wikipedia snapshot first")
    args = ap.parse_args()
    if args.fetch:
        fetch_snapshot()
        r = requests.get(DESKS_URL, headers=HEADERS, timeout=60)
        if r.ok and b"<seating" in r.content:
            DESKS.write_bytes(r.content)
    rows = build(parse(SNAPSHOT.read_text()), load_legislators(), load_desks())
    problems = check(rows)
    if problems:
        for p in problems:
            print("check:", p, file=sys.stderr)
        sys.exit(f"congress_120: {len(problems)} check problems; {OUT_JSON.name} not written.")

    order = {"Senate": 0, "House": 1}
    rows.sort(key=lambda r: (order[r["chamber"]], not r["voting"], r["state"],
                             r["senate_class"] or 0, 0 if r["district"] == "AL" else (r["district"] or 0)))
    summary = {
        "seats": len(rows),
        "new_members": {c: sum(1 for r in rows if r["chamber"] == c and r["new_member"]) for c in order},
        "party": {c: {p: sum(1 for r in rows if r["chamber"] == c and r["voting"] and r["party"] == p)
                      for p in sorted({r["party"] for r in rows if r["party"]})} for c in order},
    }
    out = {
        "congress": 120,
        "term_starts": "2027-01-03",
        "as_of": datetime.date.today().isoformat(),
        "sources": [WIKI_URL, LEGISLATOR_BASE + "legislators-current.yaml",
                    "https://ballotpedia.org/Election_results,_2026:_New_members_elected_to_Congress", DESKS_PAGE],
        "note": "One row per seat. new_member = serving in that chamber for the first time (Ballotpedia's "
                "definition); former members returning after a gap and House members moving to the Senate are "
                "described in prior_service. dc_office is the member's current office and is blank for new "
                "members until office assignments are published. senate_desk_119 is the senator's desk on the Senate floor in "
                "the current (119th Congress) seating plan; the 120th Congress plan is set after January 3, 2027, "
                "and senators who are new to the Senate have no desk yet.",
        "summary": summary,
        "members": rows,
    }
    OUT_JSON.write_text(json.dumps(out, indent=1, ensure_ascii=False) + "\n")
    fields = ["chamber", "state", "state_code", "seat", "district", "senate_class", "voting", "name", "party",
              "new_member", "prior_service", "bioguide", "dc_office", "senate_desk_119", "next_election", "notes", "successor",
              "wikipedia", "source"]
    with OUT_CSV.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    print(f"congress_120: {len(rows)} seats; new members {summary['new_members']}; party {summary['party']}")


if __name__ == "__main__":
    main()
