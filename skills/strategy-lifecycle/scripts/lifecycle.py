#!/usr/bin/env python3
"""Core of strategy-lifecycle: declarations, the decision log, scorecards, gates.

A strategy moves research -> backtest -> paper -> micro_probe -> live, or ends
killed / retired. At every stage its rules, promotion gates and kill
conditions are DECLARED before the data that judges them arrives:

  - a declaration is frozen once results exist after it. Changing it needs an
    explicit re-declaration with a reason; the change is logged with a diff and
    the evaluation window restarts, so old data never counts toward new rules
    (no silent goalpost moves, in either direction)
  - every declaration, verdict, promotion, kill and ratchet step goes to an
    append-only, hash-chained JSONL decision log; `verify()` detects edits
  - entering a stage that risks real money (micro_probe, live) needs a named
    human approval

Results are fill-conditioned trade outcomes, one JSON object per line (the
registry stamps `recorded_at` when they are added; only results recorded after
the current declaration count toward its gates):
    {"ts": epoch or ISO, "stage": "paper", "event": "KXHIGHNY-26DEC22",
     "stake": 18.92, "pnl": 2.08, "won": true, "p_implied": 0.86,
     "cohort": "maker"}
  stake     dollars at risk (premium paid for a binary contract)
  p_implied the win probability the entry price implied (the price paid per
            $1 payout, fees excluded); for a NO bought at $0.86 it is 0.86

Dependencies: Python 3.9+ standard library only.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

STAGES = ["research", "backtest", "paper", "micro_probe", "live"]
TERMINAL = ["killed", "retired"]
MONEY_STAGES = {"micro_probe", "live"}

# Gate and kill keys the scorecard can judge. Anything else is refused at declaration.
GATE_KEYS = {
    "min_trades": ("trades", ">="),
    "min_days": ("days", ">="),
    "min_ev_per_stake": ("ev_per_stake", ">="),
    "max_p_value": ("p_value_no_edge", "<="),        # evidence of an edge vs fair prices
    "max_top5_share": ("top5_share", "<="),
    "both_halves_positive": ("both_halves_positive", "=="),
    "max_drawdown": ("max_drawdown", "<="),
    "min_fill_ratio": ("fill_ratio", ">="),            # live/paper EV ratio, when supplied
}
KILL_KEYS = {
    "claimed_edge_p_below": "p_value_claimed",          # P(this few wins | claimed edge) below x
    "max_loss": "total_pnl",                            # total pnl at or below -x
    "max_drawdown": "max_drawdown",
}


class LifecycleError(Exception):
    pass


def _now() -> float:
    return time.time()


def to_epoch(ts) -> float:
    if isinstance(ts, (int, float)):
        return float(ts)
    return datetime.fromisoformat(str(ts).replace("Z", "+00:00")).timestamp()


def _canon(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


# ── append-only decision log ────────────────────────────────────────
class DecisionLog:
    """JSONL, one record per line, each carrying the hash of the previous one."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def records(self) -> list[dict]:
        if not self.path.exists():
            return []
        with open(self.path) as fh:
            return [json.loads(line) for line in fh if line.strip()]

    def _last_hash(self) -> str:
        recs = self.records()
        return recs[-1]["hash"] if recs else "genesis"

    def append(self, kind: str, strategy: str, **data) -> dict:
        if {"ts", "kind", "strategy", "prev", "hash"} & set(data):
            raise LifecycleError("reserved decision-log field in data")
        rec = {"ts": _now(), "kind": kind, "strategy": strategy, **data,
               "prev": self._last_hash()}
        rec["hash"] = hashlib.sha256(_canon(rec).encode()).hexdigest()
        with open(self.path, "a") as fh:
            fh.write(_canon(rec) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        return rec

    def verify(self) -> tuple[bool, str]:
        prev = "genesis"
        for i, rec in enumerate(self.records(), 1):
            body = {k: v for k, v in rec.items() if k != "hash"}
            if rec.get("prev") != prev:
                return False, f"record {i}: chain broken (prev hash mismatch)"
            if hashlib.sha256(_canon(body).encode()).hexdigest() != rec.get("hash"):
                return False, f"record {i}: contents edited after writing"
            prev = rec["hash"]
        return True, "ok"


# ── declarations ────────────────────────────────────────────────────
def validate_declaration(d: dict) -> None:
    for k in ("name", "hypothesis", "stage", "rules", "gates", "kill"):
        if k not in d:
            raise LifecycleError(f"declaration missing '{k}'")
    if d["stage"] not in STAGES:
        raise LifecycleError(f"stage must be one of {STAGES}")
    for k in d["gates"]:
        if k not in GATE_KEYS:
            raise LifecycleError(f"unknown gate '{k}' (known: {sorted(GATE_KEYS)})")
    for k in d["kill"]:
        if k not in KILL_KEYS and k != "claimed_edge":
            raise LifecycleError(f"unknown kill condition '{k}' (known: {sorted(KILL_KEYS)} + claimed_edge)")
    if "claimed_edge_p_below" in d["kill"] and "claimed_edge" not in d["kill"]:
        raise LifecycleError("claimed_edge_p_below needs claimed_edge (win-prob points above p_implied)")


def declaration_hash(d: dict) -> str:
    keep = {k: d[k] for k in ("name", "hypothesis", "stage", "rules", "gates", "kill")}
    return hashlib.sha256(_canon(keep).encode()).hexdigest()[:16]


class Registry:
    """A directory: strategies/<name>.json, results/<name>.jsonl, decisions.jsonl."""

    def __init__(self, root: str | Path):
        self.root = Path(root)
        (self.root / "strategies").mkdir(parents=True, exist_ok=True)
        (self.root / "results").mkdir(parents=True, exist_ok=True)
        self.log = DecisionLog(self.root / "decisions.jsonl")

    def _spath(self, name: str) -> Path:
        if not name or "/" in name or name.startswith("."):
            raise LifecycleError("bad strategy name")
        return self.root / "strategies" / f"{name}.json"

    def get(self, name: str) -> dict:
        p = self._spath(name)
        if not p.exists():
            raise LifecycleError(f"no strategy '{name}'")
        return json.loads(p.read_text())

    def names(self) -> list[str]:
        return sorted(p.stem for p in (self.root / "strategies").glob("*.json"))

    def _write(self, d: dict) -> None:
        p = self._spath(d["name"])
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(d, indent=2, sort_keys=True))
        tmp.replace(p)

    def declare(self, decl: dict, redeclare_reason: Optional[str] = None) -> dict:
        """New strategy, or a change to an existing one. A change after results
        have arrived under the current declaration needs `redeclare_reason`."""
        decl = copy.deepcopy(decl)
        validate_declaration(decl)
        name = decl["name"]
        exists = self._spath(name).exists()
        if exists:
            cur = self.get(name)
            if cur["stage"] in TERMINAL:
                raise LifecycleError(f"'{name}' is {cur['stage']}; declare a new name to try again")
            if declaration_hash(decl) == declaration_hash(cur):
                return cur
            if decl["stage"] != cur["stage"]:
                raise LifecycleError("stage changes go through promote(), not declare()")
            seen = self.results(name, since=cur["effective_from"], stage=cur["stage"])
            if seen and not redeclare_reason:
                raise LifecycleError(
                    f"'{name}' already has {len(seen)} result(s) under declaration v{cur['version']}; "
                    "changing rules, gates or kill conditions after data arrives requires an explicit "
                    "re-declaration with a reason (and restarts the evaluation window)")
            diff = {k: {"from": cur.get(k), "to": decl[k]} for k in ("hypothesis", "rules", "gates", "kill")
                    if cur.get(k) != decl[k]}
            decl.update(version=cur["version"] + 1, created=cur["created"],
                        history=cur.get("history", []) + [{"version": cur["version"],
                                                           "hash": cur["hash"],
                                                           "effective_from": cur["effective_from"]}])
            kind = "redeclare"
        else:
            diff = None
            decl.update(version=1, created=_now(), history=[])
            kind = "declare"
        decl["effective_from"] = _now()
        decl["hash"] = declaration_hash(decl)
        decl.setdefault("approvals", [])
        self._write(decl)
        self.log.append(kind, name, version=decl["version"], stage=decl["stage"], decl_hash=decl["hash"],
                        reason=redeclare_reason, diff=diff, declaration={
                            k: decl[k] for k in ("hypothesis", "rules", "gates", "kill")})
        return decl

    # results
    def add_results(self, name: str, rows: list[dict]) -> int:
        cur = self.get(name)
        p = self.root / "results" / f"{name}.jsonl"
        n = 0
        with open(p, "a") as fh:
            for r in rows:
                for k in ("ts", "stake", "pnl", "won", "p_implied"):
                    if k not in r:
                        raise LifecycleError(f"result missing '{k}': {r}")
                # recorded_at, not the trade time, decides which declaration a
                # result was judged under: a backtest's trades are old, but the
                # data ARRIVED now
                r = dict(r, ts=to_epoch(r["ts"]), recorded_at=_now())
                r.setdefault("stage", cur["stage"])
                fh.write(_canon(r) + "\n")
                n += 1
        return n

    def results(self, name: str, since: Optional[float] = None, stage: Optional[str] = None) -> list[dict]:
        p = self.root / "results" / f"{name}.jsonl"
        if not p.exists():
            return []
        out = []
        with open(p) as fh:
            for line in fh:
                if line.strip():
                    r = json.loads(line)
                    if (since is None or r["recorded_at"] >= since) and \
                            (stage is None or r["stage"] == stage):
                        out.append(r)
        return sorted(out, key=lambda r: r["ts"])

    def window(self, name: str) -> list[dict]:
        """Results that count: the current stage, recorded since the current declaration."""
        cur = self.get(name)
        return self.results(name, since=cur["effective_from"], stage=cur["stage"])

    # stage changes
    def promote(self, name: str, to_stage: str, evidence: dict, gates: dict, kill: dict,
                approved_by: Optional[str] = None, rules: Optional[dict] = None) -> dict:
        cur = self.get(name)
        if cur["stage"] in TERMINAL:
            raise LifecycleError(f"'{name}' is {cur['stage']}")
        if STAGES.index(to_stage) != STAGES.index(cur["stage"]) + 1:
            raise LifecycleError(f"can only promote {cur['stage']} -> "
                                 f"{STAGES[STAGES.index(cur['stage']) + 1] if cur['stage'] != 'live' else '(none)'}")
        if to_stage in MONEY_STAGES and not approved_by:
            raise LifecycleError(f"entering {to_stage} risks real money: needs approved_by=<person>")
        new = dict(cur, stage=to_stage, gates=gates, kill=kill, rules=rules or cur["rules"])
        validate_declaration(new)
        new.update(version=cur["version"] + 1, effective_from=_now(),
                   history=cur.get("history", []) + [{"version": cur["version"], "hash": cur["hash"],
                                                      "effective_from": cur["effective_from"],
                                                      "stage": cur["stage"]}])
        new["hash"] = declaration_hash(new)
        if approved_by:
            new["approvals"] = cur.get("approvals", []) + [{"stage": to_stage, "by": approved_by,
                                                            "ts": _now()}]
        self._write(new)
        self.log.append("promote", name, frm=cur["stage"], to=to_stage, version=new["version"],
                        decl_hash=new["hash"], approved_by=approved_by, evidence=evidence,
                        declaration={k: new[k] for k in ("rules", "gates", "kill")})
        return new

    def end(self, name: str, how: str, reason: str, evidence: Optional[dict] = None) -> dict:
        if how not in TERMINAL:
            raise LifecycleError(f"how must be one of {TERMINAL}")
        cur = self.get(name)
        if cur["stage"] in TERMINAL:
            return cur
        new = dict(cur, stage=how, ended={"from": cur["stage"], "reason": reason, "ts": _now()})
        self._write(new)
        self.log.append(how, name, frm=cur["stage"], reason=reason, evidence=evidence)
        return new


# ── scorecard ───────────────────────────────────────────────────────
def poisson_binomial_tail(probs: list[float], k: int, upper: bool) -> float:
    """P(X >= k) if upper else P(X <= k), X = sum of independent Bernoulli(p_i)."""
    dist = [1.0]
    for p in probs:
        p = min(1.0, max(0.0, p))
        nxt = [0.0] * (len(dist) + 1)
        for i, v in enumerate(dist):
            nxt[i] += v * (1 - p)
            nxt[i + 1] += v * p
        dist = nxt
    return min(1.0, sum(dist[k:]) if upper else sum(dist[:k + 1]))


def max_drawdown(pnls: list[float]) -> float:
    peak = cum = dd = 0.0
    for x in pnls:
        cum += x
        peak = max(peak, cum)
        dd = max(dd, peak - cum)
    return dd


def scorecard(rows: list[dict], claimed_edge: Optional[float] = None,
              reference_ev_per_stake: Optional[float] = None) -> dict:
    """Fill-conditioned results -> the metrics gates are judged on.

    p_value_no_edge   P(at least this many wins | every trade won exactly as
                      often as its price implied). Small = evidence of an edge.
    p_value_claimed   P(at most this many wins | each trade's win prob was
                      p_implied + claimed_edge). Small = the claimed edge is
                      falsified (the pre-registered kill test).
    """
    rows = sorted(rows, key=lambda r: r["ts"])
    n = len(rows)
    pnls = [r["pnl"] for r in rows]
    stake = sum(r["stake"] for r in rows)
    wins = sum(1 for r in rows if r["won"])
    probs = [r["p_implied"] for r in rows]
    days = sorted({datetime.fromtimestamp(r["ts"], tz=timezone.utc).strftime("%Y-%m-%d") for r in rows})
    by_event = defaultdict(float)
    for r in rows:
        by_event[r.get("event") or r["ts"]] += r["pnl"]
    ev_pnls = sorted(by_event.values(), reverse=True)
    pos = sum(v for v in ev_pnls if v > 0)
    half = n // 2
    first, second = sum(pnls[:half]), sum(pnls[half:])
    out = {
        "trades": n, "days": len(days), "events": len(by_event),
        "total_pnl": round(sum(pnls), 4), "stake": round(stake, 4),
        "ev_per_stake": round(sum(pnls) / stake, 5) if stake else None,
        "wins": wins, "expected_wins_at_price": round(sum(probs), 3),
        "p_value_no_edge": round(poisson_binomial_tail(probs, wins, upper=True), 5) if n else None,
        "top5_share": round(sum(v for v in ev_pnls[:5] if v > 0) / pos, 4) if pos > 0 else None,
        "first_half_pnl": round(first, 4), "second_half_pnl": round(second, 4),
        "both_halves_positive": bool(n >= 2 and first > 0 and second > 0),
        "max_drawdown": round(max_drawdown(pnls), 4),
        "maker_share": round(sum(1 for r in rows if r.get("cohort") == "maker") / n, 3) if n else None,
    }
    if claimed_edge is not None and n:
        claimed = [min(1.0, p + claimed_edge) for p in probs]
        out["claimed_edge"] = claimed_edge
        out["expected_wins_if_claimed"] = round(sum(claimed), 3)
        out["p_value_claimed"] = round(poisson_binomial_tail(claimed, wins, upper=False), 5)
    if reference_ev_per_stake and out["ev_per_stake"] is not None:
        out["fill_ratio"] = round(out["ev_per_stake"] / reference_ev_per_stake, 4)
    return out


# ── gates ───────────────────────────────────────────────────────────
@dataclass
class Verdict:
    decision: str                       # PROMOTE | KILL | CONTINUE
    passed: list = field(default_factory=list)
    failed: list = field(default_factory=list)
    kills: list = field(default_factory=list)
    score: dict = field(default_factory=dict)


def _cmp(v, op, x) -> bool:
    if v is None:
        return False
    return {">=": v >= x, "<=": v <= x, "==": v == x}[op]


def evaluate(decl: dict, rows: list[dict], reference_ev_per_stake: Optional[float] = None) -> Verdict:
    kill = decl.get("kill", {})
    s = scorecard(rows, kill.get("claimed_edge"), reference_ev_per_stake)
    v = Verdict("CONTINUE", score=s)
    for k, x in kill.items():
        if k == "claimed_edge":
            continue
        metric = KILL_KEYS[k]
        val = s.get(metric)
        if val is None:
            continue
        if k == "claimed_edge_p_below" and val < x:
            v.kills.append(f"claimed edge {kill['claimed_edge']:+.3f} falsified: "
                           f"P(<= {s['wins']} wins | claimed) = {val:.4f} < {x}")
        elif k == "max_loss" and val <= -abs(x):
            v.kills.append(f"total pnl {val:.2f} <= -{abs(x)}")
        elif k == "max_drawdown" and val >= x:
            v.kills.append(f"drawdown {val:.2f} >= {x}")
    for k, x in decl.get("gates", {}).items():
        metric, op = GATE_KEYS[k]
        (v.passed if _cmp(s.get(metric), op, x) else v.failed).append(
            f"{k}: {metric} = {s.get(metric)} (needs {op} {x})")
    if v.kills:
        v.decision = "KILL"
    elif not v.failed and decl.get("gates"):
        v.decision = "PROMOTE"
    return v
