"""Running Claude as the analyst, headless, with a narrow set of permissions.

Three kinds of runs, each in its own folder with everything it may read:
- morning   var/runs/<session>/                 full review before the open → report.json
- intraday  var/runs/<session>/intraday-HHMM/   one event (price move / material news) → report.json
- evening   var/runs/<session>/evening/         post-mortems of closed trades, weekly playbook
- audit     var/runs/<session>/audit/           weekly independent audit of the analyst's work (see audit.py)

Claude Code runs in --restricted mode inside that folder: file tools are confined to it, shell access
is limited to `trader research` and `trader check`, plus web search and fetch. It cannot touch the
database, the limits or the code.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from datetime import date, datetime
from pathlib import Path

from . import calendar
from . import audit as audit_mod
from .audit import AuditReport, build_scorecard, latest_for_analyst as latest_audit_for_analyst, save as save_audit
from .briefing import build_brief
from .db import DEFAULT_DB, connect, iso, log_event, transaction, utcnow
from .decisions import AnalystReport
from .marketdata import YahooData
from .portfolio import closed_trades
from .reviews import EveningReport

ROOT = Path(__file__).resolve().parents[2]
RUNS = Path(os.environ.get("TRADER_RUNS", ROOT / "var" / "runs"))
PLAYBOOK = Path(os.environ.get("TRADER_PLAYBOOK", ROOT / "var" / "playbook.md"))
CLAUDE = os.environ.get("TRADER_CLAUDE_BIN", shutil.which("claude") or str(Path.home() / ".npm-global/bin/claude"))
TIMEOUT_S = {"morning": 45 * 60, "intraday": 20 * 60, "evening": 30 * 60, "invest": 30 * 60, "audit": 40 * 60}

# User decision 2026-10-11: Opus with high effort for every analyst run (morning, intraday, evening).
ANALYST_MODEL = "opus"
ANALYST_EFFORT = "high"

TOOLS = "Read,Write,Edit,Glob,Grep,Bash,WebSearch,WebFetch"
ALLOWED = ["Read", "Write", "Edit", "Glob", "Grep", "WebSearch", "WebFetch",
           "Bash(trader research:*)", "Bash(trader check:*)"]


def run_id_for(session: date, kind: str = "morning", suffix: str | None = None) -> str:
    return f"{session.isoformat()}-{kind}" + (f"-{suffix}" if suffix else "")


def run_dir(session: date, run_id: str | None = None) -> Path:
    base = RUNS / session.isoformat()
    if run_id is None or run_id.endswith("-morning"):
        return base
    return base / run_id[len(session.isoformat()) + 1:]


def _playbook() -> str | None:
    return PLAYBOOK.read_text() if PLAYBOOK.exists() else None


def _common_files(d: Path, now: datetime) -> None:
    d.mkdir(parents=True, exist_ok=True)
    playbook = _playbook()
    (d / "brief.md").write_text(build_brief(connect(), YahooData(), now, playbook))
    shutil.copyfile(ROOT / "docs" / "SYSTEM.md", d / "rules.md")
    shutil.copyfile(ROOT / "docs" / "INVESTING.md", d / "investing.md")
    if playbook:
        (d / "playbook.md").write_text(playbook)
    advice = latest_audit_for_analyst()
    if advice:
        (d / "audit.md").write_text(advice)


def prepare(session: date, now: datetime) -> Path:
    d = run_dir(session)
    _common_files(d, now)
    (d / "report.schema.json").write_text(json.dumps(AnalystReport.model_json_schema(), ensure_ascii=False, indent=2))
    return d


# Which agent runs the analyst: "claude" (Claude Code, restricted mode) or "hermes" (a dedicated profile whose
# terminal and files live in a Docker container that sees only the run folder). Same files in, same files out.
AGENT = os.environ.get("TRADER_AGENT", "claude")
HERMES = os.environ.get("TRADER_HERMES_BIN", shutil.which("hermes") or str(Path.home() / ".local/bin/hermes"))
HERMES_PROFILE = os.environ.get("TRADER_HERMES_PROFILE", "trader-analyst")
HERMES_MODEL = os.environ.get("TRADER_HERMES_MODEL", "claude-opus-5-5")
HERMES_TOOLSETS = "web,file,terminal"


def hermes_isolation_problem(profile: str = HERMES_PROFILE) -> str | None:
    """Why this Hermes profile must not run the analyst, or None when its terminal is sandboxed.

    The analyst may only touch its run folder. Claude Code enforces that with --restricted; for Hermes the
    boundary is a Docker container, so refuse to run unless the profile is set up exactly like that."""
    import yaml

    cfg_path = Path.home() / ".hermes" / "profiles" / profile / "config.yaml"
    if not cfg_path.exists():
        return f"profile {profile} not found ({cfg_path})"
    cfg = yaml.safe_load(cfg_path.read_text()) or {}
    term = cfg.get("terminal") or {}
    if term.get("backend") != "docker":
        return "terminal.backend must be docker"
    if term.get("docker_mount_cwd_to_workspace") is not True:
        return "terminal.docker_mount_cwd_to_workspace must be true (only the run folder is mounted)"
    if term.get("docker_volumes"):
        return "terminal.docker_volumes must be empty"
    if term.get("container_persistent") is not False:
        return "terminal.container_persistent must be false (one fresh container per run)"
    if (cfg.get("approvals") or {}).get("mode") not in ("off", "yolo"):
        return "approvals.mode must be off: a headless run cannot answer prompts, the container is the boundary"
    return None


def _invoke(run_id: str, kind: str, d: Path, prompt: str, now: datetime) -> dict:
    if AGENT == "hermes":
        return _invoke_hermes(run_id, kind, d, prompt, now)
    return _invoke_claude(run_id, kind, d, prompt, now)


def _invoke_hermes(run_id: str, kind: str, d: Path, prompt: str, now: datetime) -> dict:
    problem = hermes_isolation_problem()
    if problem:
        return {"run_id": run_id, "kind": kind, "agent": "hermes", "exit_code": -1, "seconds": 0, "is_error": True,
                "error": f"hermes isolation: {problem}"}
    prompt += "\n" + (ROOT / "prompts" / "hermes_addendum.md").read_text()
    usage = d / "hermes_usage.json"
    cmd = [HERMES, "-p", HERMES_PROFILE, "-z", prompt, "--in", str(d), "-m", HERMES_MODEL, "--provider", "anthropic",
           "--reasoning", ANALYST_EFFORT, "-t", HERMES_TOOLSETS, "--usage-file", str(usage)]
    conn = connect()
    with transaction(conn):
        log_event(conn, "analyst_started", {"run_id": run_id, "kind": kind, "dir": str(d), "agent": "hermes"}, now)
    started = time.monotonic()
    try:
        proc = subprocess.run(cmd, cwd=d, env=dict(os.environ, TRADER_DB=str(DEFAULT_DB)), capture_output=True, text=True,
                              timeout=TIMEOUT_S[kind], stdin=subprocess.DEVNULL)
        out, err, code = proc.stdout, proc.stderr, proc.returncode
    except subprocess.TimeoutExpired as exc:
        out, err, code = exc.stdout or "", "timeout", -1
    out = out if isinstance(out, str) else out.decode()
    (d / "hermes_output.txt").write_text(out)
    if err:
        (d / "hermes_stderr.txt").write_text(err if isinstance(err, str) else err.decode())
    result: dict = {"run_id": run_id, "kind": kind, "agent": "hermes", "exit_code": code,
                    "seconds": round(time.monotonic() - started), "models": [HERMES_MODEL], "effort": ANALYST_EFFORT}
    if usage.exists():
        try:
            result["usage"] = json.loads(usage.read_text())
        except json.JSONDecodeError:
            result["usage_unparsed"] = True
    return result


def _invoke_claude(run_id: str, kind: str, d: Path, prompt: str, now: datetime) -> dict:
    env = dict(os.environ, PATH=f"{ROOT / '.venv' / 'bin'}:{os.environ.get('PATH', '')}", TRADER_DB=str(DEFAULT_DB))
    cmd = [CLAUDE, "-p", prompt, "--model", ANALYST_MODEL, "--effort", ANALYST_EFFORT,
           "--restricted", "--strict-mcp-config", "--tools", TOOLS, "--allowedTools", *ALLOWED,
           "--permission-mode", "dontAsk", "--permission-prompts", "none",
           "--no-session-persistence", "--output-format", "json"]
    conn = connect()
    with transaction(conn):
        log_event(conn, "analyst_started", {"run_id": run_id, "kind": kind, "dir": str(d)}, now)
    started = time.monotonic()
    try:
        proc = subprocess.run(cmd, cwd=d, env=env, capture_output=True, text=True, timeout=TIMEOUT_S[kind],
                              stdin=subprocess.DEVNULL)
        out, err, code = proc.stdout, proc.stderr, proc.returncode
    except subprocess.TimeoutExpired as exc:
        out, err, code = exc.stdout or "", "timeout", -1
    out = out if isinstance(out, str) else out.decode()
    (d / "claude_output.json").write_text(out)
    if err:
        (d / "claude_stderr.txt").write_text(err if isinstance(err, str) else err.decode())
    result: dict = {"run_id": run_id, "kind": kind, "exit_code": code, "seconds": round(time.monotonic() - started)}
    try:
        meta = json.loads(out)
        result.update({k: meta.get(k) for k in ("is_error", "num_turns", "total_cost_usd", "duration_ms")})
        result["models"] = sorted((meta.get("modelUsage") or {}).keys())
        result["effort"] = ANALYST_EFFORT
    except (json.JSONDecodeError, TypeError):
        result["output_unparsed"] = True
    return result


def _finish(result: dict, now: datetime | None = None) -> dict:
    conn = connect()
    with transaction(conn):
        log_event(conn, "analyst_finished", result, now or utcnow())
    return result


def _check_report(d: Path, run_id: str, result: dict) -> None:
    report = d / "report.json"
    if not report.exists():
        result.update(report_valid=False, error="report.json not written")
        return
    try:
        rep = AnalystReport.model_validate_json(report.read_text())
        result["report_valid"] = rep.run_id == run_id
        result["decisions"] = len(rep.decisions)
        if rep.run_id != run_id:
            result["error"] = f"run_id {rep.run_id} != {run_id}"
    except Exception as exc:
        result.update(report_valid=False, error=str(exc)[:2000])


# ---- morning ------------------------------------------------------------------------------------

def run(session: date, now: datetime | None = None) -> dict:
    now = now or utcnow()
    d = prepare(session, now)
    rid = run_id_for(session)
    prompt = (ROOT / "prompts" / "morning.md").read_text() + f"\n\nЗадание: утренний разбор, сессия {session}, run_id = \"{rid}\".\n"
    result = _invoke(rid, "morning", d, prompt, now)
    _check_report(d, rid, result)
    result["analysis_written"] = (d / "analysis.md").exists()
    return _finish(result)


# ---- intraday -----------------------------------------------------------------------------------

def pending_review(conn) -> dict | None:
    """The latest requested intraday review that has not started yet."""
    for r in conn.execute("SELECT payload FROM events WHERE kind = 'review_requested' ORDER BY id DESC LIMIT 20"):
        req = json.loads(r["payload"])
        started = conn.execute(
            "SELECT 1 FROM events WHERE kind = 'analyst_started' AND json_extract(payload,'$.run_id') = ?",
            (req["run_id"],)).fetchone()
        if not started:
            return req
    return None


def _trigger_md(req: dict) -> str:
    lines = ["# Почему тебя разбудили", ""]
    for t in req["triggers"]:
        lines.append(f"## {t['symbol']}")
        lines.append(f"- {t['detail']}")
        for h in t.get("headlines", []):
            lines.append(f"- Новость: [{h['title']}]({h['link']}) — {h['source']}")
        lines.append("")
    lines.append(f"Разрешено решать только по: {', '.join(req['symbols'])}. Действия: HOLD, ADD, SELL. Новых покупок нет.")
    return "\n".join(lines)


def run_intraday(now: datetime | None = None) -> dict:
    now = now or utcnow()
    conn = connect()
    req = pending_review(conn)
    if req is None:
        return {"skipped": "no pending review"}
    session = date.fromisoformat(req["session"])
    rid = req["run_id"]
    d = run_dir(session, rid)
    _common_files(d, now)
    (d / "trigger.md").write_text(_trigger_md(req))
    (d / "report.schema.json").write_text(json.dumps(AnalystReport.model_json_schema(), ensure_ascii=False, indent=2))
    prompt = (ROOT / "prompts" / "intraday.md").read_text() + (
        f"\n\nЗадание: внеплановый разбор, сессия {session}, run_id = \"{rid}\", акции: {', '.join(req['symbols'])}.\n")
    result = _invoke(rid, "intraday", d, prompt, now)
    _check_report(d, rid, result)
    result["analysis_written"] = (d / "analysis.md").exists()
    return _finish(result)


# ---- invest: free cash above the user's limit → find more stocks ---------------------------------

def pending_invest(conn) -> dict | None:
    for r in conn.execute("SELECT payload FROM events WHERE kind = 'invest_requested' ORDER BY id DESC LIMIT 10"):
        req = json.loads(r["payload"])
        started = conn.execute(
            "SELECT 1 FROM events WHERE kind = 'analyst_started' AND json_extract(payload,'$.run_id') = ?",
            (req["run_id"],)).fetchone()
        if not started:
            return req
    return None


def run_invest(now: datetime | None = None) -> dict:
    now = now or utcnow()
    req = pending_invest(connect())
    if req is None:
        return {"skipped": "no pending invest round"}
    session = date.fromisoformat(req["session"])
    rid = req["run_id"]
    d = run_dir(session, rid)
    _common_files(d, now)
    (d / "report.schema.json").write_text(json.dumps(AnalystReport.model_json_schema(), ensure_ascii=False, indent=2))
    prompt = ((ROOT / "prompts" / "morning.md").read_text() + "\n\n" + (ROOT / "prompts" / "invest.md").read_text()
              + f"\n\nЗадание: круг доинвестирования {req['round']}, сессия {session}, run_id = \"{rid}\", "
              f"свободно ${req['free_cash']:,.2f} при лимите свободных денег ${req['max_free_cash']:,.2f}.\n")
    result = _invoke(rid, "invest", d, prompt, now)
    _check_report(d, rid, result)
    result["analysis_written"] = (d / "analysis.md").exists()
    return _finish(result)


# ---- evening ------------------------------------------------------------------------------------

def is_last_session_of_week(session: date) -> bool:
    nxt = calendar.next_session(date.fromordinal(session.toordinal() + 1))
    return nxt.isocalendar()[:2] != session.isocalendar()[:2]


def _closed_md(conn, trades) -> str:
    lines = ["# Сделки, закрытые за сессию", ""]
    for t in trades:
        lines.append(f"## {t.symbol} — closed_ts `{t.closed_ts}`")
        lines.append(f"- Открыта {t.opened_ts}, закрыта {t.closed_ts}; вложено ${t.cost:.2f}, "
                     f"получено ${t.proceeds:.2f}, результат {t.pnl:+.2f} ({t.pnl_pct:+.2f}%); выход: {', '.join(t.exit_roles)}")
        lines.append("- Решения по бумаге за время позиции:")
        for r in conn.execute(
            "SELECT ts, action, status, reason, body FROM decisions WHERE symbol = ? AND ts >= ? AND ts <= ? ORDER BY id",
            (t.symbol, t.opened_ts[:10], t.closed_ts),
        ):
            body = json.loads(r["body"])
            lines.append(f"  - {r['ts'][:16]} {r['action']} ({r['status']}: {r['reason']})")
            for k in ("thesis", "catalyst", "invalidation", "risks", "reason", "note"):
                if body.get(k):
                    lines.append(f"    - {k}: {body[k]}")
            for k in ("stop", "target", "trail_pct", "trail_after", "limit_price", "conviction", "horizon_days"):
                if body.get(k) is not None:
                    lines.append(f"    - {k}: {body[k]}")
        lines.append("- Исполнения:")
        for f in conn.execute(
            "SELECT f.ts, f.side, f.qty, f.price, o.role FROM fills f JOIN orders o ON o.id = f.order_id "
            "WHERE f.symbol = ? AND f.ts >= ? AND f.ts <= ? ORDER BY f.id", (t.symbol, t.opened_ts, t.closed_ts),
        ):
            lines.append(f"  - {f['ts'][:16]} {f['side']} {f['qty']:g} @ {f['price']:.2f} ({f['role']})")
        lines.append("")
    return "\n".join(lines)


def _all_reviews_md(conn) -> str:
    lines = ["# Все разборы закрытых сделок", ""]
    for r in conn.execute("SELECT * FROM trade_reviews ORDER BY id"):
        b = json.loads(r["body"])
        lines.append(f"- {r['closed_ts'][:10]} {r['symbol']} {r['pnl']:+.2f}$ — тезис {b['thesis_verdict']}. "
                     f"Урок: {b['lesson']} Упустил: {b['missed']}")
    return "\n".join(lines)


def evening_due(conn, session: date) -> tuple[list, bool]:
    reviewed = {(r["symbol"], r["closed_ts"]) for r in conn.execute("SELECT symbol, closed_ts FROM trade_reviews")}
    trades = [t for t in closed_trades(conn) if (t.symbol, t.closed_ts) not in reviewed]
    weekly = is_last_session_of_week(session)
    return trades, weekly


def run_evening(session: date, now: datetime | None = None) -> dict:
    now = now or utcnow()
    conn = connect()
    trades, weekly = evening_due(conn, session)
    rid = run_id_for(session, "evening")
    d = run_dir(session, rid)
    _common_files(d, now)
    (d / "closed_trades.md").write_text(_closed_md(conn, trades) if trades else "Сделок для разбора нет.")
    (d / "all_reviews.md").write_text(_all_reviews_md(conn))
    (d / "evening.schema.json").write_text(json.dumps(EveningReport.model_json_schema(), ensure_ascii=False, indent=2))
    before = (d / "playbook.md").read_text() if (d / "playbook.md").exists() else None
    task = (f"\n\nЗадание: вечерний разбор, сессия {session}, run_id = \"{rid}\". "
            f"Сделок к разбору: {len(trades)}. Обновление плейбука на этой неделе: {'ДА' if weekly else 'нет'}.\n")
    result = _invoke(rid, "evening", d, (ROOT / "prompts" / "evening.md").read_text() + task, now)
    result["weekly"] = weekly
    out = d / "evening.json"
    try:
        rep = EveningReport.model_validate_json(out.read_text())
        if rep.run_id != rid:
            raise ValueError(f"run_id {rep.run_id} != {rid}")
        by_key = {(t.symbol, t.closed_ts): t for t in trades}
        saved = 0
        with transaction(conn):
            for rv in rep.reviews:
                t = by_key.get((rv.symbol, rv.closed_ts))
                if t is None:
                    continue
                conn.execute(
                    "INSERT OR IGNORE INTO trade_reviews (ts, run_id, symbol, opened_ts, closed_ts, pnl, body) VALUES (?,?,?,?,?,?,?)",
                    (iso(now), rid, t.symbol, t.opened_ts, t.closed_ts, t.pnl, rv.model_dump_json()))
                saved += 1
        result.update(report_valid=True, reviews_saved=saved, reviews_expected=len(trades))
        new_pb = (d / "playbook.md").read_text() if (d / "playbook.md").exists() else None
        if weekly and new_pb and new_pb != before:
            PLAYBOOK.parent.mkdir(parents=True, exist_ok=True)
            hist = PLAYBOOK.parent / "playbook_history"
            hist.mkdir(exist_ok=True)
            (hist / f"{session.isoformat()}.md").write_text(new_pb)
            PLAYBOOK.write_text(new_pb)
            result["playbook_updated"] = True
    except Exception as exc:
        result.update(report_valid=False, error=str(exc)[:2000])
    return _finish(result)


# ---- audit: weekly, independent of the analyst --------------------------------------------------

def run_audit(session: date, now: datetime | None = None) -> dict:
    now = now or utcnow()
    conn = connect()
    rid = run_id_for(session, "audit")
    d = run_dir(session, rid)
    d.mkdir(parents=True, exist_ok=True)
    (d / "scorecard.md").write_text(build_scorecard(conn, YahooData(), now))
    trades = closed_trades(conn)
    (d / "closed_trades.md").write_text(_closed_md(conn, trades) if trades else "Закрытых сделок нет.")
    (d / "analyst_self_review.md").write_text(_all_reviews_md(conn))
    shutil.copyfile(ROOT / "docs" / "SYSTEM.md", d / "rules.md")
    shutil.copyfile(ROOT / "docs" / "INVESTING.md", d / "investing.md")
    playbook = _playbook()
    if playbook:
        (d / "playbook.md").write_text(playbook)
    prev = sorted(audit_mod.AUDITS.glob("*.md"), reverse=True)[:1]
    (d / "previous_audit.md").write_text(prev[0].read_text() if prev else "Прошлых аудитов нет.")
    (d / "audit.schema.json").write_text(json.dumps(AuditReport.model_json_schema(), ensure_ascii=False, indent=2))
    task = (f"\n\nЗадание: недельный аудит, сессия {session}, run_id = \"{rid}\". "
            f"Закрытых сделок: {len(trades)}.\n")
    result = _invoke(rid, "audit", d, (ROOT / "prompts" / "audit.md").read_text() + task, now)
    try:
        rep = AuditReport.model_validate_json((d / "audit.json").read_text())
        if rep.run_id != rid:
            raise ValueError(f"run_id {rep.run_id} != {rid}")
        save_audit(rep, session, (d / "audit.md").read_text())
        result.update(report_valid=True, verdict=rep.verdict, findings=len(rep.findings))
        with transaction(conn):
            log_event(conn, "audit_saved", {"run_id": rid, "verdict": rep.verdict, "findings": len(rep.findings)}, now)
    except Exception as exc:
        result.update(report_valid=False, error=str(exc)[:2000])
    return _finish(result)
