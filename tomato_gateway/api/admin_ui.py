"""Small server-rendered, token-protected control-plane admin UI."""

import hashlib
import hmac
import html
import os
import secrets
import time
from decimal import Decimal
from urllib.parse import parse_qs

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..core.database import get_db
from ..core.models_db import (
    ApiKey,
    Policy,
    ShadowResult,
    Team,
    TeamGuardrailSettings,
    TeamRoutingPolicy,
    TeamShadowPolicy,
)
from ..storage.repositories_db import ControlPlaneRepository, RATE_LIMIT_POLICY

router = APIRouter()
basic_auth = HTTPBasic(auto_error=False)
CSRF_TTL_SECONDS = 3600


def require_admin(
    credentials: HTTPBasicCredentials | None = Depends(basic_auth),
) -> None:
    expected = os.getenv("TOMATO_ADMIN_TOKEN", "")
    if not expected:
        raise HTTPException(
            status_code=503,
            detail="Admin UI is disabled; configure TOMATO_ADMIN_TOKEN.",
        )
    if (
        credentials is None
        or not secrets.compare_digest(credentials.username, "admin")
        or not secrets.compare_digest(credentials.password, expected)
    ):
        raise HTTPException(
            status_code=401,
            detail="Admin credentials are invalid.",
            headers={"WWW-Authenticate": "Basic"},
        )


def _new_csrf_token(secret: str) -> str:
    timestamp = str(int(time.time()))
    nonce = secrets.token_urlsafe(18)
    message = f"{timestamp}.{nonce}"
    signature = hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()
    return f"{message}.{signature}"


def _verify_csrf_token(token: str, secret: str) -> bool:
    try:
        timestamp, nonce, signature = token.split(".", 2)
        if abs(int(time.time()) - int(timestamp)) > CSRF_TTL_SECONDS:
            return False
    except (ValueError, TypeError):
        return False
    message = f"{timestamp}.{nonce}"
    expected = hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()
    return secrets.compare_digest(signature, expected)


async def _read_form(request: Request) -> dict[str, str]:
    raw = (await request.body()).decode("utf-8", errors="replace")
    parsed = parse_qs(raw, keep_blank_values=True, max_num_fields=100)
    return {key: values[-1] for key, values in parsed.items()}


def _e(value) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


def _headers() -> dict[str, str]:
    return {
        "Cache-Control": "no-store",
        "Pragma": "no-cache",
        "Content-Security-Policy": (
            "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
            "base-uri 'none'; frame-ancestors 'none'"
        ),
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
    }


def _form(csrf: str, action: str, fields: str, button: str) -> str:
    return (
        f'<form method="post" action="{_e(action)}">'
        f'<input type="hidden" name="csrf" value="{_e(csrf)}">'
        f"{fields}<button type=\"submit\">{_e(button)}</button></form>"
    )


def _render_page(
    db: Session,
    *,
    message: str = "",
    one_time_key: str | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    secret = os.getenv("TOMATO_ADMIN_TOKEN", "")
    csrf = _new_csrf_token(secret)
    teams = db.query(Team).order_by(Team.id).all()
    keys = db.query(ApiKey).order_by(ApiKey.team_id, ApiKey.id).all()
    key_by_team: dict[int, list[ApiKey]] = {}
    for key in keys:
        key_by_team.setdefault(key.team_id, []).append(key)

    rate_policies = {
        row.team_id: int(row.policy_value)
        for row in db.query(Policy)
        .filter(Policy.policy_type == RATE_LIMIT_POLICY)
        .all()
    }
    guardrails = {
        row.team_id: row for row in db.query(TeamGuardrailSettings).all()
    }
    shadow_policies = {
        row.team_id: row for row in db.query(TeamShadowPolicy).all()
    }
    routing_policies = {
        row.team_id: row for row in db.query(TeamRoutingPolicy).all()
    }
    shadow_results = (
        db.query(ShadowResult)
        .order_by(ShadowResult.created_at.desc())
        .limit(20)
        .all()
    )

    team_cards = []
    for team in teams:
        pii_on, topics = ControlPlaneRepository(db).get_guardrail_settings(team.id)
        cache_enabled, threshold, ttl = ControlPlaneRepository(db).get_semantic_cache_policy(team.id)
        shadow = shadow_policies.get(team.id)
        routing = routing_policies.get(team.id)
        team_keys = key_by_team.get(team.id, [])
        key_rows = []
        for key in team_keys:
            revoke_form = ""
            if key.is_active:
                revoke_form = _form(
                    csrf,
                    f"/admin/keys/{key.id}/revoke",
                    "",
                    "Revoke",
                )
            key_rows.append(
                "<tr>"
                f"<td>{key.id}</td><td>{_e(key.name)}</td>"
                f"<td><code>{_e(key.key_prefix)}…</code></td>"
                f"<td>{'active' if key.is_active else 'revoked'}</td>"
                f"<td>{revoke_form}</td></tr>"
            )
        if not key_rows:
            key_rows.append('<tr><td colspan="5">No API keys yet.</td></tr>')

        create_key_form = _form(
            csrf,
            "/admin/keys/create",
            '<input type="hidden" name="team_id" value="'
            + _e(team.id)
            + '"><label>Key name <input name="name" maxlength="120" required></label> '
            '<label>Key RPM override <input name="rpm" type="number" min="1"></label> ',
            "Create key",
        )
        budget_form = _form(
            csrf,
            f"/admin/teams/{team.id}/budget",
            f'<label>Budget INR <input name="budget_inr" type="number" min="0" step="0.01" value="{_e(team.budget_limit)}" required></label> ',
            "Save budget",
        )
        rpm_form = _form(
            csrf,
            f"/admin/teams/{team.id}/rate-limit",
            f'<label>Team RPM <input name="rpm" type="number" min="1" value="{_e(rate_policies.get(team.id, ""))}"></label> ',
            "Save RPM",
        )
        guardrail_form = _form(
            csrf,
            f"/admin/teams/{team.id}/guardrails",
            '<label><input type="checkbox" name="pii_enabled"'
            + (" checked" if pii_on else "")
            + '> PII redaction enabled</label><br>'
            f'<label>Blocked literal topics (one per line)<br><textarea name="blocked_topics" rows="3">{_e(chr(10).join(topics))}</textarea></label> ',
            "Save guardrails",
        )
        cache_form = _form(
            csrf,
            f"/admin/teams/{team.id}/cache",
            '<label><input type="checkbox" name="enabled"'
            + (" checked" if cache_enabled else "")
            + '> Semantic cache enabled</label> '
            f'<label>Similarity threshold <input name="threshold" type="number" min="0" max="1" step="0.01" value="{_e(threshold)}"></label> '
            f'<label>TTL seconds <input name="ttl" type="number" min="1" max="2592000" value="{_e(ttl)}"></label> ',
            "Save cache policy",
        )
        shadow_form = _form(
            csrf,
            f"/admin/teams/{team.id}/shadow",
            '<label><input type="checkbox" name="enabled"'
            + (" checked" if shadow is not None and shadow.enabled else "")
            + '> Shadow enabled</label> '
            f'<label>Candidate model <input name="candidate_model" maxlength="200" value="{_e(shadow.candidate_model if shadow else "")}"></label> '
            f'<label>Sample rate (0–1) <input name="sample_rate" type="number" min="0" max="1" step="0.01" value="{_e(shadow.sample_rate if shadow else 1)}"></label> ',
            "Save shadow policy",
        )
        routing_form = _form(
            csrf,
            f"/admin/teams/{team.id}/routing",
            f'<label>Model for <code>model: auto</code> <input name="auto_model" maxlength="200" value="{_e(routing.auto_model if routing else "")}" required></label> ',
            "Save routing",
        )
        team_cards.append(
            f"<section><h2>{_e(team.name)} <small>(team {team.id})</small></h2>"
            f"<p>Budget: INR {_e(team.budget_limit)} | Current spend: INR {_e(team.current_spend)} | "
            f"Reserved: INR {_e(team.reserved_spend)}</p>"
            f"<div class='row'>{budget_form}{rpm_form}</div>"
            f"<h3>API keys</h3><table><thead><tr><th>ID</th><th>Name</th><th>Prefix</th><th>Status</th><th></th></tr></thead>"
            f"<tbody>{''.join(key_rows)}</tbody></table>{create_key_form}"
            f"<h3>Guardrails</h3>{guardrail_form}"
            f"<h3>Semantic cache</h3>{cache_form}"
            f"<h3>Automatic model routing</h3>{routing_form}"
            f"<h3>Shadow traffic</h3>{shadow_form}</section>"
        )

    shadow_rows = []
    for result in shadow_results:
        shadow_rows.append(
            "<tr>"
            f"<td>{_e(result.created_at)}</td><td>{result.team_id}</td>"
            f"<td>{_e(result.source_model)} → {_e(result.candidate_model)}</td>"
            f"<td>{_e(result.status)}</td><td>{_e(result.exact_match)}</td>"
            f"<td>INR {_e(result.cost_inr)}</td><td>{_e(result.error_type)}</td>"
            "</tr>"
        )
    if not shadow_rows:
        shadow_rows.append('<tr><td colspan="7">No shadow runs recorded.</td></tr>')

    key_panel = ""
    if one_time_key:
        key_panel = (
            '<div class="secret"><strong>Copy this API key now; it will not be shown again:</strong>'
            f"<pre>{_e(one_time_key)}</pre></div>"
        )
    safe_message = f"<p class='message'>{_e(message)}</p>" if message else ""
    create_team_form = _form(
        csrf,
        "/admin/teams/create",
        '<label>Name <input name="name" maxlength="120" required></label> '
        '<label>Budget INR <input name="budget_inr" type="number" min="0" step="0.01" value="500" required></label> '
        '<label>Team RPM <input name="rpm" type="number" min="1" value="60"></label> ',
        "Create team",
    )
    content = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>Tomato Gateway Admin</title>
<style>
body{{font:15px system-ui,sans-serif;max-width:1180px;margin:2rem auto;padding:0 1rem;background:#f7f8fa;color:#17212b}}
section,.panel{{background:white;border:1px solid #dce2e8;border-radius:10px;padding:1rem;margin:1rem 0}}
h1,h2,h3{{margin:.4rem 0 .8rem}}small{{color:#586777}}form{{display:inline-flex;gap:.6rem;align-items:end;flex-wrap:wrap;margin:.35rem .5rem .35rem 0}}
label{{display:inline-flex;gap:.35rem;align-items:center}}input,textarea,button{{font:inherit;padding:.45rem;border:1px solid #aeb9c4;border-radius:5px}}
button{{background:#174ea6;color:#fff;border:0;cursor:pointer}}table{{border-collapse:collapse;width:100%;margin:.5rem 0}}td,th{{border-bottom:1px solid #e1e6eb;padding:.45rem;text-align:left}}
.row{{display:flex;gap:1rem;flex-wrap:wrap}}.message{{background:#e8f3ff;padding:.7rem}}.secret{{background:#fff3cd;border:1px solid #e4c85a;padding:.8rem;overflow-wrap:anywhere}}
pre{{white-space:pre-wrap}}code{{background:#eef1f4;padding:.15rem .3rem}}
</style></head><body>
<h1>Tomato Gateway Admin</h1>{safe_message}{key_panel}
<div class="panel"><h2>Create team</h2>{create_team_form}</div>
{''.join(team_cards)}
<section><h2>Recent shadow comparisons</h2>
<table><thead><tr><th>Created</th><th>Team</th><th>Models</th><th>Status</th><th>Exact match</th><th>Cost</th><th>Error</th></tr></thead>
<tbody>{''.join(shadow_rows)}</tbody></table></section>
</body></html>"""
    return HTMLResponse(content, status_code=status_code, headers=_headers())


def _check_csrf(form: dict[str, str]) -> None:
    secret = os.getenv("TOMATO_ADMIN_TOKEN", "")
    if not _verify_csrf_token(form.get("csrf", ""), secret):
        raise HTTPException(status_code=403, detail="Form expired or CSRF token invalid; reload the admin page.")


def _redirect(message: str) -> RedirectResponse:
    # Keep success messages out of query strings and logs; simply return to UI.
    return RedirectResponse(url="/admin", status_code=303, headers=_headers())


@router.get("/admin", response_class=HTMLResponse)
def admin_home(
    _authorized: None = Depends(require_admin),
    db: Session = Depends(get_db),
):
    return _render_page(db)


@router.post("/admin/teams/create", response_class=HTMLResponse)
async def create_team(
    request: Request,
    _authorized: None = Depends(require_admin),
    db: Session = Depends(get_db),
):
    form = await _read_form(request)
    _check_csrf(form)
    try:
        repo = ControlPlaneRepository(db)
        rpm = int(form["rpm"]) if form.get("rpm") else None
        team = repo.create_team(
            form.get("name", ""),
            budget_limit=Decimal(form.get("budget_inr", "500")),
            rate_limit_per_minute=rpm,
        )
        return _render_page(db, message=f"Created team {team.name} (ID {team.id}).")
    except (ValueError, KeyError, IntegrityError):
        db.rollback()
        return _render_page(db, message="Could not create team; check the fields and unique team name.", status_code=400)


@router.post("/admin/teams/{team_id}/budget")
async def set_budget(
    team_id: int,
    request: Request,
    _authorized: None = Depends(require_admin),
    db: Session = Depends(get_db),
):
    form = await _read_form(request)
    _check_csrf(form)
    try:
        team = ControlPlaneRepository(db).set_team_budget(
            team_id, Decimal(form.get("budget_inr", ""))
        )
        return _render_page(db, message=f"Saved INR {team.budget_limit} budget for team {team.name}.")
    except (ValueError, ArithmeticError):
        db.rollback()
        return _render_page(db, message="Could not update budget; check the amount and team.", status_code=400)


@router.post("/admin/teams/{team_id}/rate-limit")
async def set_rate_limit(
    team_id: int,
    request: Request,
    _authorized: None = Depends(require_admin),
    db: Session = Depends(get_db),
):
    form = await _read_form(request)
    _check_csrf(form)
    try:
        ControlPlaneRepository(db).set_team_rate_limit(team_id, int(form.get("rpm", "")))
        return _render_page(db, message="Saved team requests-per-minute limit.")
    except (ValueError, TypeError):
        db.rollback()
        return _render_page(db, message="Could not update rate limit; check the value and team.", status_code=400)


@router.post("/admin/keys/create", response_class=HTMLResponse)
async def create_key(
    request: Request,
    _authorized: None = Depends(require_admin),
    db: Session = Depends(get_db),
):
    form = await _read_form(request)
    _check_csrf(form)
    try:
        team_id = int(form.get("team_id", ""))
        rpm = int(form["rpm"]) if form.get("rpm") else None
        key, raw_key = ControlPlaneRepository(db).create_api_key(
            team_id,
            form.get("name", ""),
            rate_limit_per_minute=rpm,
        )
        return _render_page(
            db,
            message=f"Created API key {key.id}; copy it now.",
            one_time_key=raw_key,
        )
    except (ValueError, TypeError, KeyError):
        db.rollback()
        return _render_page(db, message="Could not create key; check team, name, and RPM.", status_code=400)


@router.post("/admin/keys/{key_id}/revoke")
async def revoke_key(
    key_id: int,
    request: Request,
    _authorized: None = Depends(require_admin),
    db: Session = Depends(get_db),
):
    form = await _read_form(request)
    _check_csrf(form)
    if not ControlPlaneRepository(db).revoke_api_key(key_id):
        return _render_page(db, message="API key was not found.", status_code=404)
    return _render_page(db, message=f"Revoked API key {key_id}.")


@router.post("/admin/teams/{team_id}/guardrails")
async def set_guardrails(
    team_id: int,
    request: Request,
    _authorized: None = Depends(require_admin),
    db: Session = Depends(get_db),
):
    form = await _read_form(request)
    _check_csrf(form)
    try:
        repo = ControlPlaneRepository(db)
        repo.set_pii_redaction(team_id, form.get("pii_enabled") == "on")
        repo.set_blocked_topics(
            team_id,
            form.get("blocked_topics", "").splitlines(),
        )
        return _render_page(db, message="Saved PII and blocked-topic policies.")
    except ValueError:
        db.rollback()
        return _render_page(db, message="Could not save guardrails; verify the team and topic lengths.", status_code=400)


@router.post("/admin/teams/{team_id}/cache")
async def set_cache_policy(
    team_id: int,
    request: Request,
    _authorized: None = Depends(require_admin),
    db: Session = Depends(get_db),
):
    form = await _read_form(request)
    _check_csrf(form)
    try:
        ControlPlaneRepository(db).set_semantic_cache_policy(
            team_id,
            enabled=form.get("enabled") == "on",
            similarity_threshold=float(form.get("threshold", "0.92")),
            ttl_seconds=int(form.get("ttl", "3600")),
        )
        return _render_page(db, message="Saved semantic-cache policy.")
    except (ValueError, TypeError):
        db.rollback()
        return _render_page(db, message="Could not save cache settings; verify threshold, TTL, and team.", status_code=400)


@router.post("/admin/teams/{team_id}/shadow")
async def set_shadow_policy(
    team_id: int,
    request: Request,
    _authorized: None = Depends(require_admin),
    db: Session = Depends(get_db),
):
    form = await _read_form(request)
    _check_csrf(form)
    try:
        team_exists = db.query(Team.id).filter(Team.id == team_id).first()
        if team_exists is None:
            raise ValueError("Unknown team.")
        candidate_model = form.get("candidate_model", "").strip()
        enabled = form.get("enabled") == "on"
        sample_rate = float(form.get("sample_rate", "1"))
        if not 0 <= sample_rate <= 1:
            raise ValueError("Sample rate must be between zero and one.")
        if enabled and not candidate_model:
            raise ValueError("Candidate model is required when shadow traffic is enabled.")
        policy = (
            db.query(TeamShadowPolicy)
            .filter(TeamShadowPolicy.team_id == team_id)
            .one_or_none()
        )
        if policy is None:
            policy = TeamShadowPolicy(
                team_id=team_id,
                enabled=enabled,
                candidate_model=candidate_model or "(disabled)",
                sample_rate=sample_rate,
            )
            db.add(policy)
        else:
            policy.enabled = enabled
            policy.candidate_model = candidate_model or "(disabled)"
            policy.sample_rate = sample_rate
        db.commit()
        return _render_page(db, message="Saved shadow-traffic policy.")
    except (ValueError, TypeError):
        db.rollback()
        return _render_page(db, message="Could not save shadow settings; verify candidate model and sample rate.", status_code=400)


@router.post("/admin/teams/{team_id}/routing")
async def set_routing_policy(
    team_id: int,
    request: Request,
    _authorized: None = Depends(require_admin),
    db: Session = Depends(get_db),
):
    form = await _read_form(request)
    _check_csrf(form)
    try:
        policy = ControlPlaneRepository(db).set_auto_model(
            team_id, form.get("auto_model", "")
        )
        return _render_page(
            db,
            message=f"Requests using model='auto' will use {policy.auto_model} for this team.",
        )
    except ValueError:
        db.rollback()
        return _render_page(
            db,
            message="Could not save routing policy; verify team and concrete model ID.",
            status_code=400,
        )
