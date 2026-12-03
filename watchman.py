#!/usr/bin/env python3
"""WATCHMAN: checks that the JOB_APP really shows every job that comes in, and keeps a log.

It does NOT change the listener. It only reads:
  * the listener's own record (state branch: seen.json, alerts.csv, health.json, meta.json)
  * the live job lists (Simplify, vanshb03, Jobright) the same way the listener reads them
and answers:
  1. Is every source alive?                        (health.json)
  2. Does every app tab get jobs?                  (alerts.csv, same tab rules as the app)
  3. Is any job in the live lists unknown to us?   (list vs seen.json)  <- "jobs that never arrive"
  4. Which H1B_LIST companies are silent, and why? (direct feed ok / feed down / list only)
  5. How old is each upstream list?                (GitHub commit time)

Run (Mac, from this folder):
    python3 watchman.py                       # full check, prints a report, appends to logs/watchman.log
    python3 watchman.py --find "hudson river" # why is this company / job (not) in the app?
    python3 watchman.py --json out.json       # also write the machine-readable report (the app's Health sheet reads it)
    python3 watchman.py --state-dir state     # read the state from a local folder instead of GitHub (used in the Action)
"""
import argparse, csv, io, json, os, sys, time
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import sources, rules                                          # noqa: E402  (same code the listener uses)

RAW = "https://raw.githubusercontent.com/purnavasanth01/JOB-LISTENER/state/"
CENTRAL = ZoneInfo("America/Chicago")
NOW = datetime.now(timezone.utc)

# Same tab rules as JOB_APP (index.html, ACCOUNTS.us.tabs). "quiet_h" = hours without a new alert before we warn.
TABS = [
    ("H1B_LIST", lambda r, t: r["rank"] != "", 24),
    ("Jobright", lambda r, t: t == "jobright", 6),
    ("Workday", lambda r, t: t == "workday", 24),
    ("Greenhouse", lambda r, t: t == "greenhouse", 72),
    ("Simplify", lambda r, t: t in ("simplify", "vansh"), 12),
]
# (name, upstream repo, branch, file that changes when new jobs come) -> how old is the list we depend on?
UPSTREAM = [
    ("simplify", "SimplifyJobs/Summer2027-Internships", "dev", ".github/scripts/listings.json"),
    ("vansh", "vanshb03/Summer2027-Internships", "dev", ".github/scripts/listings.json"),
    ("jobright-swe", "jobright-ai/2026-Software-Engineer-Internship", "master", "README.md"),
    ("jobright-data", "jobright-ai/2026-Data-Analysis-Internship", "master", "README.md"),
]


def get(url, token=False):
    h = {"User-Agent": "job-watchman"}
    if token and os.environ.get("GITHUB_TOKEN"):
        h["Authorization"] = "Bearer " + os.environ["GITHUB_TOKEN"]
    return urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=60).read().decode("utf-8", "replace")


def read_state(name, state_dir):
    if state_dir:
        with open(os.path.join(state_dir, name), encoding="utf-8") as f:
            return f.read()
    return get(RAW + name)


def parse_iso(s):
    try:
        return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def age_min(dt):
    return None if dt is None else int((NOW - dt).total_seconds() / 60)


def fmt_age(m):
    if m is None:
        return "?"
    if m < 90:
        return "%dm" % m
    if m < 60 * 36:
        return "%dh" % (m // 60)
    return "%dd" % (m // 1440)


def central_to_utc(s):
    try:
        return datetime.strptime(s, "%Y-%m-%d %H:%M").replace(tzinfo=CENTRAL).astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def load(state_dir):
    seen = json.loads(read_state("seen.json", state_dir))
    health = json.loads(read_state("health.json", state_dir))
    meta = json.loads(read_state("meta.json", state_dir))
    alerts = list(csv.DictReader(io.StringIO(read_state("alerts.csv", state_dir))))
    targets = json.load(open(os.path.join(HERE, "targets.json")))["companies"]
    return seen, health, meta, alerts, targets


def upstream_ages():
    out = {}
    for name, repo, br, path in UPSTREAM:
        try:
            d = json.loads(get("https://api.github.com/repos/%s/commits?sha=%s&path=%s&per_page=1" % (repo, br, path), True))
            out[name] = age_min(parse_iso(d[0]["commit"]["committer"]["date"]))
        except Exception as e:                                  # rate limit etc.: not fatal
            out[name] = None
    return out


def live_lists():
    """Fetch the 3 aggregator lists exactly like the listener does (no etag = full download)."""
    out = {}
    for name, fn in (("simplify", sources.list_simplify), ("vansh", sources.list_vansh), ("jobright", sources.list_jobright)):
        try:
            out[name] = fn({}, {}, None) or []
        except Exception as e:
            out[name] = e
    return out


def audit_lists(live, seen):
    url_known = set()
    for e in seen.values():
        url_known.update(e.get("k") or [])
    res = {}
    for name, jobs in live.items():
        if isinstance(jobs, Exception):
            res[name] = {"error": "%s: %s" % (type(jobs).__name__, jobs)}
            continue
        c = {"active": len(jobs), "alert": 0, "drop": 0, "dup": 0, "seed": 0, "unknown": 0}
        unknown = []
        for j in jobs:
            e = seen.get(j["key"])
            if e is None:
                keys = rules.url_keys(j.get("url")) | {j["key"]}
                if keys & url_known:
                    c["dup"] += 1               # same job already known through another source
                    continue
                c["unknown"] += 1
                unknown.append("%s | %s | %s" % (j["company"], (j["title"] or "")[:60], j.get("posted") or ""))
                continue
            o = e.get("o", "")
            c["dup" if o.startswith("dup") else "seed" if o.startswith("seed") else o if o in c else "drop"] += 1
        c["unknown_examples"] = unknown[:8]
        res[name] = c
    return res


def audit_tabs(alerts):
    rows = []
    for name, fn, quiet_h in TABS:
        mine = [r for r in alerts if fn(r, (r["source"] or "").split(":")[0])]
        times = [t for t in (central_to_utc(r["found_at"]) for r in mine) if t]
        last = max(times) if times else None
        n24 = sum(1 for t in times if (NOW - t) <= timedelta(hours=24))
        n7 = sum(1 for t in times if (NOW - t) <= timedelta(days=7))
        quiet = last is None or (NOW - last) > timedelta(hours=quiet_h)
        rows.append({"tab": name, "total": len(mine), "last24h": n24, "last7d": n7, "last_alert_min": age_min(last),
                     "quiet_after_h": quiet_h, "status": "quiet" if quiet else "ok"})
    return rows


def audit_sources(health):
    rows = []
    for sid, h in sorted(health.items()):
        ok = parse_iso(h.get("ok_at"))
        a = age_min(ok)
        bad = h.get("fails", 0) > 0 or a is None or a > 30
        rows.append({"source": sid, "count": h.get("count"), "last_ok_min": a, "fails": h.get("fails", 0),
                     "zero_since": h.get("zero_since"), "err": h.get("last_err", ""), "status": "bad" if bad else "ok"})
    return rows


def audit_targets(targets, seen, alerts, health):
    """For each H1B_LIST company: is it silent? and is it silent because its feed is down, or because it has no jobs?"""
    last_alert, n7 = {}, {}
    for r in alerts:
        t = central_to_utc(r["found_at"])
        if not t or not r["rank"]:
            continue
        cid = rules.norm_company(r["company"])
        last_alert[cid] = max(last_alert.get(cid, t), t)
        if (NOW - t) <= timedelta(days=7):
            n7[cid] = n7.get(cid, 0) + 1
    by_cid = {}
    for e in seen.values():
        by_cid.setdefault(e.get("c"), []).append(e)
    out = []
    for t in targets:
        cid = rules.norm_company(t["name"])
        direct = [sources.source_id(s) for s in (t.get("sources") or [])]
        bad = [d for d in direct if health.get(d, {}).get("fails", 0) > 0 or d not in health]
        counts = [health.get(d, {}).get("count") for d in direct]
        ents = by_cid.get(cid, [])
        outcomes = {}
        for e in ents:
            o = "dup" if e.get("o", "").startswith("dup") else e.get("o", "?")
            outcomes[o] = outcomes.get(o, 0) + 1
        la = last_alert.get(cid)
        out.append({"rank": t["rank"], "company": t["name"], "kind": "direct feed" if direct else "list only",
                    "feed_down": bad, "feed_jobs_now": sum(c or 0 for c in counts) if direct else None,
                    "alerts_7d": n7.get(cid, 0), "last_alert_min": age_min(la), "known_jobs": len(ents), "outcomes": outcomes})
    return out


def build_report(state_dir, with_live=True):
    seen, health, meta, alerts, targets = load(state_dir)
    rep = {"at": NOW.strftime("%Y-%m-%dT%H:%M:%SZ")}
    last_run = parse_iso(meta.get("last_run"))
    rep["listener_last_run_min"] = age_min(last_run)
    rep["runs_today"] = (meta.get("days", {}).get(max(meta.get("days", {"": 0})), {}) or {}).get("runs")
    rep["tabs"] = audit_tabs(alerts)
    rep["sources"] = audit_sources(health)
    rep["targets"] = audit_targets(targets, seen, alerts, health)
    rep["upstream_min"] = upstream_ages()
    rep["lists"] = audit_lists(live_lists(), seen) if with_live else {}
    problems = []
    if rep["listener_last_run_min"] is None or rep["listener_last_run_min"] > 20:
        problems.append("listener has not run for %s" % fmt_age(rep["listener_last_run_min"]))
    problems += ["source %s: %s" % (s["source"], s["err"][:80] or "no recent OK") for s in rep["sources"] if s["status"] == "bad"]
    problems += ["tab %s: no new alert for %s (limit %dh)" % (t["tab"], fmt_age(t["last_alert_min"]), t["quiet_after_h"])
                 for t in rep["tabs"] if t["status"] == "quiet"]
    for name, c in rep["lists"].items():
        if "error" in c:
            problems.append("list %s unreadable: %s" % (name, c["error"][:80]))
        elif c["unknown"] > 5:
            problems.append("list %s: %d live jobs the listener never saw" % (name, c["unknown"]))
    rep["problems"] = problems
    rep["status"] = "ok" if not problems else "warn"
    return rep, seen


def print_report(rep):
    print("WATCHMAN %s   status: %s   listener last ran %s ago (%s runs today)" % (
        rep["at"], rep["status"].upper(), fmt_age(rep["listener_last_run_min"]), rep.get("runs_today")))
    print("\nTABS (what the app shows)")
    print("  %-11s %7s %7s %6s  %-10s %s" % ("tab", "total", "24h", "7d", "last new", "status"))
    for t in rep["tabs"]:
        print("  %-11s %7d %7d %6d  %-10s %s" % (t["tab"], t["total"], t["last24h"], t["last7d"], fmt_age(t["last_alert_min"]),
                                                "OK" if t["status"] == "ok" else "QUIET (>%dh)" % t["quiet_after_h"]))
    print("\nUPSTREAM LISTS (we can only be as fast as these)")
    for name, m in rep["upstream_min"].items():
        print("  %-14s last changed %s ago" % (name, fmt_age(m)))
    print("\nLIVE LIST vs OUR RECORD (every job in the list should be known)")
    print("  %-9s %7s %6s %5s %5s %5s %8s" % ("list", "active", "alert", "drop", "dup", "seed", "UNKNOWN"))
    for name, c in rep["lists"].items():
        if "error" in c:
            print("  %-9s ERROR %s" % (name, c["error"]))
            continue
        print("  %-9s %7d %6d %5d %5d %5d %8d" % (name, c["active"], c["alert"], c["drop"], c["dup"], c["seed"], c["unknown"]))
        for ex in c["unknown_examples"]:
            print("       never seen: " + ex)
    bad = [s for s in rep["sources"] if s["status"] == "bad"]
    print("\nSOURCES: %d total, %d with problems" % (len(rep["sources"]), len(bad)))
    for s in bad:
        print("  X %s  fails=%s last ok %s ago  %s" % (s["source"], s["fails"], fmt_age(s["last_ok_min"]), s["err"][:80]))
    zero = [s["source"] for s in rep["sources"] if s["zero_since"]]
    if zero:
        print("  returning 0 jobs now (can be normal): " + ", ".join(zero))
    silent = [t for t in rep["targets"] if t["alerts_7d"] == 0]
    print("\nH1B_LIST COMPANIES with NO alert in 7 days: %d of %d" % (len(silent), len(rep["targets"])))
    for kind in ("direct feed", "list only"):
        grp = [t for t in silent if t["kind"] == kind]
        names = ", ".join("%s(#%s%s)" % (t["company"], t["rank"], " FEED DOWN" if t["feed_down"] else "") for t in grp)
        print("  %-11s %d: %s" % (kind, len(grp), names))
    print("\nPROBLEMS: " + ("none" if not rep["problems"] else ""))
    for p in rep["problems"]:
        print("  ! " + p)


def append_log(rep, path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    unknown = sum(c.get("unknown", 0) for c in rep["lists"].values() if isinstance(c, dict))
    line = "%s status=%s listener_age=%sm tabs=%s unknown=%d sources_bad=%d silent_targets=%d problems=%s\n" % (
        rep["at"], rep["status"], rep["listener_last_run_min"],
        ",".join("%s:%d/24h" % (t["tab"], t["last24h"]) for t in rep["tabs"]), unknown,
        sum(1 for s in rep["sources"] if s["status"] == "bad"), sum(1 for t in rep["targets"] if t["alerts_7d"] == 0),
        "; ".join(rep["problems"]) or "-")
    with open(path, "a", encoding="utf-8") as f:
        f.write(line)


def find(text, seen, live):
    """Why is this company/job (not) in the app?  Searches the listener's record + the live lists."""
    q = text.lower()
    hits = [(e.get("t", ""), k, e) for k, e in seen.items() if q in (e.get("ti", "") + " " + str(e.get("c", "")) + " " + k).lower()]
    hits.sort(reverse=True)
    print("In the listener's record: %d match(es) for %r (newest 25)" % (len(hits), text))
    meaning = {"alert": "ALERTED (in the app unless you hid/blacklisted it)", "drop": "DROPPED by a filter",
               "seed": "first-time seed -> backlog.csv, never alerted", "seed-drop": "first-time seed, filtered",
               "rekey": "treated as already seen"}
    for t, k, e in hits[:25]:
        o = e.get("o", "")
        print("  %s  %-34s %-45s -> %s %s" % (t, str(e.get("s"))[:34], (e.get("ti") or "")[:45],
              "DUPLICATE of " + o[4:] if o.startswith("dup:") else meaning.get(o, o), ("(" + e["r"] + ")") if e.get("r") else ""))
    print("\nIn the live lists right now:")
    n = 0
    for name, jobs in live.items():
        if isinstance(jobs, Exception):
            continue
        for j in jobs:
            if q in ((j["company"] or "") + " " + (j["title"] or "")).lower():
                n += 1
                e = seen.get(j["key"])
                print("  [%s] %s | %s | posted %s | %s" % (name, j["company"], (j["title"] or "")[:60], j.get("posted"),
                      ("known: " + e.get("o", "")) if e else "NEVER SEEN BY THE LISTENER"))
    if not n:
        print("  none (the three lists do not contain it; it would have to come from a company career feed)")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--find")
    ap.add_argument("--json")
    ap.add_argument("--state-dir")
    ap.add_argument("--log", default=os.path.join(HERE, "logs", "watchman.log"))
    ap.add_argument("--no-live", action="store_true", help="skip downloading the 3 live lists (faster)")
    a = ap.parse_args()
    if a.find:
        seen = json.loads(read_state("seen.json", a.state_dir))
        find(a.find, seen, live_lists())
        return
    rep, _ = build_report(a.state_dir, with_live=not a.no_live)
    print_report(rep)
    append_log(rep, a.log)
    if a.json:
        slim = dict(rep)
        slim["targets"] = [t for t in rep["targets"]]
        with open(a.json, "w", encoding="utf-8") as f:
            json.dump(slim, f, separators=(",", ":"))
    print("\nlog: %s" % a.log)


if __name__ == "__main__":
    main()
