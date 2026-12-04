"""Oracle survey: which markets on different venues settle on the same source, and which of them recur.

    python -m kbt.xvenue.survey                  # all venues, writes the files below
    python -m kbt.xvenue.survey --max-pages 2    # quick run

Every open market on Limitless, Myriad and Predict.fun is paired with its Polymarket counterpart
(kbt.xvenue.match). For each pair it records both sides' price/data source and who resolves the market,
then groups pairs into families: the Polymarket series (e.g. "btc-up-or-down-15m", "dota-2"), else the
other venue's series, else "one-off".

Tiers (per pair):
    A         same source, resolved automatically from a feed on both venues (no human in the loop)
    A-sports  a sports/esports result with word-for-word identical rules on both venues: the outcome
              is an objective fact and edge cases (postponement, overtime, DNP) are handled the same;
              only a resolver error remains
    B         same source, but the rules are worded differently or the outcome needs judgment
    C  sources, averaging or tie rules differ, or the windows/outcomes don't line up
    ?  links agree but the source couldn't be confirmed from the published data

Outputs:
    data/xvenue/survey_<date>.parquet           every pair (git-ignored, like all of data/)
    reports/xvenue/oracle_survey.md             the write-up
    reports/xvenue/target_series.json           recurring families with tier-A/B pairs: what to analyze
"""
import argparse
import json
from collections import Counter
from datetime import datetime, timezone

import pandas as pd

from kbt.xvenue import limitless, match, myriad, predictfun
from kbt.xvenue.http import cfg

TIER_ORDER = ["A", "A-sports", "B"]
RECURRING = {"5m", "15m", "hourly", "4h", "daily", "weekly", "monthly"}


# ---------- who resolves ----------

def resolver(m):
    """How the venue settles this market: 'auto:<feed>' when a feed decides it with no human, else who decides."""
    src = match.source_key(m)
    if m.venue == "polymarket":
        # every Polymarket market settles through UMA; feed-based ones are proposed from the feed
        return "uma (from feed)" if src["provider"] in match.PRICE_FEEDS else "uma (human proposer)"
    if m.venue == "limitless":
        return {"lumy": "auto (feed)", "sports": "auto (sports data)"}.get(m.raw.get("automationType"),
                                                                          "limitless team")
    if m.venue == "myriad":
        return f"{((m.raw.get('oracle') or {}).get('name') or 'myriad').lower()} team"
    if m.venue == "predictfun":
        prov = ((m.raw.get("_category") or {}).get("resolutionProvider") or "").lower()
        return "auto (feed)" if prov in ("chainlink", "pyth") else (prov or "predict.fun")
    return None


def is_sports(pair):
    tags = set(pair.pm.raw.get("_event_tags") or [])
    return bool(tags & {"sports", "esports"}) or pair.pm.raw.get("sportsMarketType") is not None


def is_automatic(label):
    return label is not None and (label.startswith("auto") or label == "uma (from feed)")


def tier(pair):
    c = pair.checks
    if pair.relation in ("mismatch", "different_resolution"):
        return "C"
    same = c.get("source") is True or c.get("rules_text") is True
    # a game or other event listed with a different close time: same answers, same source -> still usable
    event_ok = (pair.relation == "unverified" and c.get("outcomes") is True and c.get("source") is True
                and c.get("window") is None and not match._price_market(pair.pm, pair.other))
    if not same or (pair.relation != "equivalent" and not event_ok):
        return "?"
    auto = is_automatic(resolver(pair.pm)) and is_automatic(resolver(pair.other))
    if auto:
        return "A"
    if c.get("rules_text") is True and is_sports(pair):
        return "A-sports"
    return "B"


# ---------- families ----------

def other_series(m):
    if m.venue == "limitless":
        md = m.raw.get("metadata") or {}
        sub = md.get("frequencySubType") or m.raw.get("subFrequency")
        if m.series:
            return m.series, sub or m.raw.get("frequency")
        return None, None
    if m.venue == "predictfun":
        return m.series, None
    return None, None


def family(pair):
    s = pair.pm.raw.get("_series") or {}
    if s.get("slug"):
        return s["slug"], s.get("recurrence") or None
    slug, freq = other_series(pair.other)
    if slug:
        return f"{pair.other.venue}:{slug}", freq
    return "one-off", None


def row(pair):
    fam, rec = family(pair)
    sa, sb = match.source_key(pair.pm), match.source_key(pair.other)
    sim, same_nums = match.rules_similarity(pair.pm, pair.other)
    return {
        "family": fam, "recurrence": rec, "tier": tier(pair), "relation": pair.relation, "method": pair.method,
        "venue": pair.other.venue, "market": pair.other.market_id, "title": pair.other.title,
        "pm_market": pair.pm.market_id, "pm_slug": pair.pm.slug, "pm_title": pair.pm.title,
        "pm_source": sa["stream"] or sa["feed_id"] or sa["provider"],
        "other_source": sb["stream"] or sb["feed_id"] or sb["provider"],
        "pm_resolver": resolver(pair.pm), "other_resolver": resolver(pair.other),
        "rules_similarity": None if sim is None else round(sim, 3), "rules_same_numbers": same_nums,
        "open_ts_ms": pair.pm.open_ts_ms, "close_ts_ms": pair.pm.close_ts_ms,
        "pm_volume_24h": float(pair.pm.raw.get("volume24hr") or 0),
        "pm_tags": ",".join(pair.pm.raw.get("_event_tags") or []),
        **{f"check_{k}": v for k, v in pair.checks.items()}, "issues": "; ".join(pair.issues),
    }


# ---------- collection ----------

def collect(max_pages=None, log=print):
    log = log or (lambda *_: None)
    markets, notes = [], {}
    seen = set()
    for tt in ("clob", "amm", "group"):
        for m in limitless.iter_markets(trade_type=tt, max_pages=max_pages):
            if m.market_id not in seen:
                seen.add(m.market_id)
                markets.append(m)
    log(f"limitless: {len(seen)} markets")
    n = len(markets)
    markets += list(myriad.iter_markets(state="open", max_pages=max_pages))
    log(f"myriad: {len(markets) - n} markets")
    n = len(markets)
    if predictfun.has_key():
        predictfun.set_network("mainnet")
        notes["predictfun"] = "mainnet"
    else:
        predictfun.set_network("testnet")
        notes["predictfun"] = "testnet (no PREDICT_FUN_API_KEY): structure only, not real markets"
    markets += list(predictfun.iter_markets(max_pages=max_pages, status="OPEN"))
    log(f"predictfun ({notes['predictfun'].split(' ')[0]}): {len(markets) - n} markets")
    return markets, notes


def linked(m):
    return bool(m.external) or (match.updown_asset(m) is not None)


def run(max_pages=None, log=print):
    log = log or (lambda *_: None)
    markets, notes = collect(max_pages, log)
    r = match.Resolver()
    pairs = []
    for i, m in enumerate(markets):
        p = match.match_market(m, r)
        if p:
            pairs.append(p)
        if i and i % 250 == 0:
            log(f"  paired {len(pairs)} of {i} markets")
    df = pd.DataFrame([row(p) for p in pairs])
    venue_counts = Counter(m.venue for m in markets)
    linked_counts = Counter(m.venue for m in markets if linked(m))
    paired_counts = Counter(p.other.venue for p in pairs)
    coverage = {v: {"markets": venue_counts[v], "with_link_or_updown": linked_counts[v], "paired": paired_counts[v]}
                for v in venue_counts}
    return df, coverage, notes


# ---------- outputs ----------

def targets(df):
    """Recurring families with at least one tier-A or tier-B pair, best first."""
    if df.empty:
        return []
    out = []
    for fam, g in df.groupby("family"):
        rec = g["recurrence"].dropna().iloc[0] if g["recurrence"].notna().any() else None
        if fam == "one-off" or (rec not in RECURRING and not fam.startswith(("limitless:", "predictfun:"))):
            continue
        good = g[g["tier"].isin(TIER_ORDER)]
        if good.empty:
            continue
        out.append({
            "family": fam, "recurrence": rec,
            "tier": min(good["tier"], key=TIER_ORDER.index),
            "venues": sorted(set(good["venue"])),
            "pairs_now": int(len(good)), "pairs_other_tiers": int(len(g) - len(good)),
            "pm_source": good["pm_source"].mode().iloc[0] if good["pm_source"].notna().any() else None,
            "other_source": good["other_source"].mode().iloc[0] if good["other_source"].notna().any() else None,
            "pm_resolver": good["pm_resolver"].mode().iloc[0], "other_resolver": good["other_resolver"].mode().iloc[0],
            "pm_volume_24h": float(good["pm_volume_24h"].sum()),
            "example_pm": good["pm_slug"].iloc[0], "example_other": f"{good['venue'].iloc[0]}:{good['market'].iloc[0]}",
        })
    out.sort(key=lambda d: (TIER_ORDER.index(d["tier"]), -d["pm_volume_24h"]))
    return out


def _md_table(rows, cols):
    head = "| " + " | ".join(c for c, _ in cols) + " |\n|" + "|".join("---" for _ in cols) + "|\n"
    body = "".join("| " + " | ".join(str(f(r)).replace("|", "/") for _, f in cols) + " |\n" for r in rows)
    return head + body


def write_report(df, coverage, notes, tg, path, stamp):
    lines = [f"# Oracle survey: same market, same source, across venues\n",
             f"Run {stamp} UTC with `python -m kbt.xvenue.survey`. Polymarket is the hub: every other venue's "
             "market is paired with the Polymarket market it links to (or, for unlinked up/down markets, the same "
             "asset and window). Predict.fun: " + notes.get("predictfun", "") + ".\n",
             "## Coverage\n",
             _md_table([{"venue": v, **c} for v, c in sorted(coverage.items())],
                       [("venue", lambda r: r["venue"]), ("open markets", lambda r: r["markets"]),
                        ("published link or up/down", lambda r: r["with_link_or_updown"]),
                        ("paired with Polymarket", lambda r: r["paired"])]),
             "\n## Tiers\n",
             "- **A**: same source, settled automatically from a feed on both venues.\n"
             "- **A-sports**: a sports/esports result with word-for-word identical rules on both venues; "
             "only a resolver error remains.\n"
             "- **B**: same source, but the rules are worded differently or the outcome needs judgment, "
             "and a person settles it on at least one venue.\n"
             "- **C**: source, averaging, tie rule, window or outcomes differ.\n"
             "- **?**: linked, but the source couldn't be confirmed from published data.\n"]
    if not df.empty:
        t = df.groupby(["venue", "tier"]).size().unstack(fill_value=0)
        lines.append(_md_table([{"venue": v, **t.loc[v].to_dict()} for v in t.index],
                               [("venue", lambda r: r["venue"])] + [(c, (lambda c: lambda r: r.get(c, 0))(c))
                                                                    for c in t.columns]))
        lines.append("\n## Sources seen in pairs\n")
        src = df.groupby(["pm_source", "other_source", "tier"], dropna=False).size().reset_index(name="pairs")
        src = src.sort_values("pairs", ascending=False).head(30)
        lines.append(_md_table(src.to_dict("records"),
                               [("Polymarket source", lambda r: r["pm_source"]), ("other venue source", lambda r: r["other_source"]),
                                ("tier", lambda r: r["tier"]), ("pairs", lambda r: r["pairs"])]))
    lines.append("\n## Targets: recurring markets with the same source on two venues\n")
    lines.append("Pairs open right now; the series keep producing new ones. Sorted by tier, then Polymarket 24 h volume.\n\n")
    lines.append(_md_table(tg, [("family", lambda r: r["family"]), ("every", lambda r: r["recurrence"]),
                                ("tier", lambda r: r["tier"]), ("venues", lambda r: ", ".join(r["venues"])),
                                ("pairs now", lambda r: r["pairs_now"]), ("source", lambda r: r["pm_source"]),
                                ("resolved by (PM / other)", lambda r: f"{r['pm_resolver']} / {r['other_resolver']}"),
                                ("PM vol 24h", lambda r: f"{r['pm_volume_24h']:,.0f}")]))
    if not df.empty:
        bad = df[df["tier"] == "C"]
        if len(bad):
            lines.append("\n## Linked but different (tier C), examples\n")
            lines.append(_md_table(bad.head(15).to_dict("records"),
                                   [("venue", lambda r: r["venue"]), ("market", lambda r: r["title"][:60]),
                                    ("issues", lambda r: r["issues"][:120])]))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--max-pages", type=int, default=None, help="cap pages per venue listing (quick runs)")
    a = ap.parse_args(argv)
    c = cfg()
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
    df, coverage, notes = run(a.max_pages)
    data_dir = c.paths.raw_dir.parent / "xvenue"
    data_dir.mkdir(parents=True, exist_ok=True)
    out = data_dir / f"survey_{stamp[:10]}.parquet"
    df.to_parquet(out, index=False)
    tg = targets(df)
    rep_dir = c.paths.reports_dir / "xvenue"
    write_report(df, coverage, notes, tg, rep_dir / "oracle_survey.md", stamp)
    (rep_dir / "target_series.json").write_text(json.dumps({"generated_utc": stamp, "notes": notes,
                                                             "targets": tg}, indent=2), encoding="utf-8")
    print(f"{len(df)} pairs -> {out}\n{len(tg)} target families -> {rep_dir / 'target_series.json'}")


if __name__ == "__main__":
    main()
