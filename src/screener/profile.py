"""The screening profile: validation and hash (screener.md section 4). The owner's politics; no defaults."""
from __future__ import annotations

import hashlib
import json
import re

from .errors import ProfileError
from .snapshot import BOOL_FIELDS, NUMERIC_FIELDS, OPS

NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,39}\Z")
HHMM_RE = re.compile(r"^([01][0-9]|2[0-3]):[0-5][0-9]\Z")
DEC_RE = re.compile(r"^-?[0-9]+(\.[0-9]+)?\Z")
LIST_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}\Z")
DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")
SNAPSHOT_FIXED = {"ema_fast": 20, "ema_slow": 50, "atr_window": 15, "adv_window": 20, "relvol_window": 20}
PIPELINES = {"swing": ("STOCK", 15), "longterm": ("ETF", None),
              "day": ("STOCK", 3)}
FIELDS = NUMERIC_FIELDS | BOOL_FIELDS


def profile_hash(body: dict) -> str:
    """sha256 of the canonical JSON of the body (the same function the Analysts radar uses)."""
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _fail(msg: str):
    raise ProfileError(msg)


def _no_floats(x, path="body"):
    if isinstance(x, float):
        _fail(f"{path}: floats are refused (use an integer or a decimal string)")
    if isinstance(x, dict):
        for k, v in x.items():
            _no_floats(v, f"{path}.{k}")
    elif isinstance(x, list):
        for i, v in enumerate(x):
            _no_floats(v, f"{path}[{i}]")


def _keys(d, required, optional=(), path=""):
    if not isinstance(d, dict):
        _fail(f"{path or 'body'}: an object is required")
    missing = set(required) - set(d)
    if missing:
        _fail(f"{path or 'body'}: missing {sorted(missing)}")
    extra = set(d) - set(required) - set(optional)
    if extra:
        _fail(f"{path or 'body'}: unknown keys {sorted(extra)}")


def _int(v, lo=None, hi=None, path=""):
    if isinstance(v, bool) or not isinstance(v, int):
        _fail(f"{path}: an integer is required")
    if lo is not None and v < lo or hi is not None and v > hi:
        _fail(f"{path}: out of range")
    return v


def validate(body: dict, benchmarks) -> None:
    """Raise ProfileError unless `body` is a valid profile. `benchmarks` are the members of the list `benchmarks`."""
    _no_floats(body)
    _keys(body, ("name", "eod", "snapshot", "pipelines", "grade", "drop"), ("note",))
    if not isinstance(body["name"], str) or not NAME_RE.match(body["name"]):
        _fail("name: bad format")
    if "note" in body and (not isinstance(body["note"], str) or len(body["note"]) > 200):
        _fail("note: text of at most 200 characters")
    bench = set(benchmarks)

    e = body["eod"]
    _keys(e, ("benchmark", "completeness_pct", "not_before_ny", "min_bars"), path="eod")
    if e["benchmark"] not in bench:
        _fail("eod.benchmark: not a member of the list benchmarks")
    _int(e["completeness_pct"], 1, 100, "eod.completeness_pct")
    if not isinstance(e["not_before_ny"], str) or not HHMM_RE.match(e["not_before_ny"]):
        _fail("eod.not_before_ny: HH:MM")
    _int(e["min_bars"], 1, None, "eod.min_bars")

    s = body["snapshot"]
    _keys(s, tuple(SNAPSHOT_FIXED), ("holidays",), "snapshot")
    for k, v in SNAPSHOT_FIXED.items():
        if _int(s[k], path=f"snapshot.{k}") != v:
            _fail(f"snapshot.{k}: v1 accepts only {v}")
    if "holidays" in s and (not isinstance(s["holidays"], list)
                            or not all(isinstance(h, str) and DATE_RE.match(h) for h in s["holidays"])):
        _fail("snapshot.holidays: a list of YYYY-MM-DD")

    p = body["pipelines"]
    _keys(p, (), tuple(PIPELINES), "pipelines")
    for name, pipe in p.items():
        cls, cap = PIPELINES[name]
        _keys(pipe, ("enabled", "universe_list", "horizons", "strategies"), path=f"pipelines.{name}")
        if not isinstance(pipe["universe_list"], str) or not LIST_RE.match(pipe["universe_list"]):
            _fail(f"pipelines.{name}.universe_list: the name of a DataFeeder list (letters, digits, _ or -, at most 64)")
        if not isinstance(pipe["enabled"], bool):
            _fail(f"pipelines.{name}.enabled: a boolean")
        hz = pipe["horizons"]
        if not isinstance(hz, list) or not hz:
            _fail(f"pipelines.{name}.horizons: a non-empty list")
        for h in hz:
            _int(h, 1, cap, f"pipelines.{name}.horizons")
        if hz != sorted(set(hz)):
            _fail(f"pipelines.{name}.horizons: strictly ascending")
        names = set()
        if not isinstance(pipe["strategies"], list):
            _fail(f"pipelines.{name}.strategies: a list")
        for st in pipe["strategies"]:
            _strategy(st, cls, f"pipelines.{name}.strategies")
            if st["name"] in names:
                _fail(f"pipelines.{name}.strategies: duplicate name")
            names.add(st["name"])

    g = body["grade"]
    _keys(g, ("benchmarks", "split_tolerance_bp", "max_wait_sessions"), path="grade")
    _keys(g["benchmarks"], ("STOCK", "ETF"), path="grade.benchmarks")
    for cls, b in g["benchmarks"].items():
        if b not in bench:
            _fail(f"grade.benchmarks.{cls}: not a member of the list benchmarks")
    _int(g["split_tolerance_bp"], 0, None, "grade.split_tolerance_bp")
    _int(g["max_wait_sessions"], 0, None, "grade.max_wait_sessions")

    d = body["drop"]
    _keys(d, ("levels_bp", "window", "max_quote_age_min"), path="drop")
    lv = d["levels_bp"]
    if not isinstance(lv, list) or not lv:
        _fail("drop.levels_bp: a non-empty list")
    for x in lv:
        _int(x, 1, None, "drop.levels_bp")
    if any(a >= b for a, b in zip(lv, lv[1:])):
        _fail("drop.levels_bp: strictly ascending")
    _keys(d["window"], ("tz", "open", "close"), path="drop.window")
    if d["window"]["tz"] != "America/New_York":
        _fail("drop.window.tz: only America/New_York")
    for k in ("open", "close"):
        if not isinstance(d["window"][k], str) or not HHMM_RE.match(d["window"][k]):
            _fail(f"drop.window.{k}: HH:MM")
    if d["window"]["open"] >= d["window"]["close"]:                 # zero-padded HH:MM compares as text
        _fail("drop.window: open must be before close (a window that never holds would silently never run)")
    _int(d["max_quote_age_min"], 1, None, "drop.max_quote_age_min")


def _strategy(st, cls, path):
    _keys(st, ("name", "asset_class", "direction", "filters", "rank_by", "max_ideas"), path=path)
    if not isinstance(st["name"], str) or not NAME_RE.match(st["name"]):
        _fail(f"{path}.name: bad format")
    if st["asset_class"] != cls:
        _fail(f"{path}.asset_class: this pipeline takes {cls}")
    if st["direction"] != "long":
        _fail(f"{path}.direction: only long in v1")
    _int(st["max_ideas"], 1, None, f"{path}.max_ideas")
    if not isinstance(st["filters"], list):
        _fail(f"{path}.filters: a list")
    for f in st["filters"]:
        _keys(f, ("field", "op", "value"), path=f"{path}.filters")
        if f["field"] not in FIELDS:
            _fail(f"{path}.filters.field: not in the closed vocabulary")
        if f["op"] not in OPS:
            _fail(f"{path}.filters.op: not in the closed vocabulary")
        if f["field"] in BOOL_FIELDS:
            if f["op"] not in ("==", "!=") or not isinstance(f["value"], bool):
                _fail(f"{path}.filters: a boolean field takes == or != and true or false")
        elif not (isinstance(f["value"], str) and DEC_RE.match(f["value"])):
            _fail(f"{path}.filters.value: a decimal string")
    r = st["rank_by"]
    _keys(r, ("field", "order"), path=f"{path}.rank_by")
    if r["field"] not in NUMERIC_FIELDS or r["order"] not in ("asc", "desc"):
        _fail(f"{path}.rank_by: bad field or order")
