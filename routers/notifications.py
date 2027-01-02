from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel
import time as _time
from sqlalchemy.orm import Session, joinedload
from uuid import UUID
from typing import Optional, List
from datetime import datetime, timezone
import models
from services import auth
from database import get_db

router = APIRouter(prefix="/notifications", tags=["Notifications"])

_RECAP_SEND_COOLDOWN: dict[str, float] = {}


class EmailPrefsPayload(BaseModel):
    mode: str  # 'all' | 'essential_only'


def _resolve_user_from_bearer_or_token(
    request: Request,
    db: Session,
    token: Optional[str],
    expected_purpose: str,
) -> tuple[models.User, Optional[dict]]:
    """
    Authenticates via EITHER a signed retention JWT (?token=...) OR an Authorization Bearer token.
    Returns (user, retention_token_payload_or_none).
    """
    if token:
        from services.retention_email_service import verify_retention_token

        try:
            payload = verify_retention_token(token, expected_purpose)
            uid = UUID(str(payload["sub"]))
        except Exception:
            raise HTTPException(status_code=401, detail="Invalid or expired link token.")
        u = db.query(models.User).filter(models.User.id == uid).first()
        if not u:
            raise HTTPException(status_code=404, detail="Account not found.")
        return u, payload

    auth_header = request.headers.get("authorization") or ""
    if auth_header.lower().startswith("bearer "):
        raw_jwt = auth_header.split(" ", 1)[1].strip()
        if raw_jwt:
            try:
                u = auth.get_current_user(token=raw_jwt, db=db)
                return u, None
            except Exception:
                pass

    raise HTTPException(status_code=401, detail="Authentication required.")


def _mask_email(addr: str) -> str:
    if not addr or "@" not in addr:
        return addr or ""
    local, dom = addr.split("@", 1)
    if len(local) <= 2:
        return f"{local[0]}***@{dom}"
    return f"{local[:2]}{'*' * min(6, max(2, len(local) - 2))}@{dom}"


@router.get("", status_code=status.HTTP_200_OK)
def get_user_notifications(
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    skip: Optional[int] = Query(None, ge=0),
    category: Optional[str] = Query(None),
    user = Depends(auth.get_current_user),
    db: Session = Depends(get_db)
):
    """Fetches paginated in-app notifications for the authenticated user."""
    effective_offset = skip if skip is not None else offset
    query = (
        db.query(models.UserNotification)
        .filter(models.UserNotification.user_id == user.id)
        .options(joinedload(models.UserNotification.sender))
    )

    if category and category.lower() != "all":
        query = query.filter(models.UserNotification.category == category.lower())

    total = query.count()
    items = query.order_by(models.UserNotification.created_at.desc()).offset(effective_offset).limit(limit).all()

    unread_count = (
        db.query(models.UserNotification)
        .filter(models.UserNotification.user_id == user.id, models.UserNotification.is_read == False)
        .count()
    )

    # Fetch all claimed objective codes for this user to guarantee persistent claimed status
    claimed_codes = set(
        r[0] for r in db.query(models.UserObjectiveProgress.objective_code)
        .filter(models.UserObjectiveProgress.user_id == user.id, models.UserObjectiveProgress.is_claimed == True)
        .all()
    )

    results = []
    for item in items:
        sender_data = None
        if item.sender:
            sender_data = {
                "id": str(item.sender.id),
                "name": f"{item.sender.first_name} {item.sender.last_name}".strip(),
                "username": getattr(item.sender, "username", None) or item.sender.first_name,
                "email": item.sender.email
            }

        data_p = dict(item.data_payload or {})
        is_claimed = False
        body_text = item.body or ""
        if item.category == "objective_completed":
            c = data_p.get("code") or data_p.get("objective_code")
            if c in claimed_codes or data_p.get("is_claimed"):
                is_claimed = True
                data_p["is_claimed"] = True
                if "• Claimed" not in body_text:
                    body_text = f"{body_text} • Claimed"

        results.append({
            "id": str(item.id),
            "title": item.title,
            "body": body_text,
            "category": item.category or "general",
            "action_route": item.action_route,
            "data_payload": data_p,
            "is_read": bool(item.is_read),
            "is_claimed": is_claimed,
            "created_at": item.created_at.isoformat() if item.created_at else datetime.now(timezone.utc).isoformat(),
            "sender": sender_data
        })

    return {
        "unread_count": unread_count,
        "total": total,
        "items": results,
        "notifications": results
    }


@router.get("/unread-count", status_code=status.HTTP_200_OK)
def get_unread_count(
    user = Depends(auth.get_current_user),
    db: Session = Depends(get_db)
):
    """Fast endpoint for syncing the in-app bottom bar and bell badges."""
    count = (
        db.query(models.UserNotification)
        .filter(models.UserNotification.user_id == user.id, models.UserNotification.is_read == False)
        .count()
    )
    return {"unread_count": count}


@router.put("/read-all", status_code=status.HTTP_200_OK)
def mark_all_notifications_as_read(
    user = Depends(auth.get_current_user),
    db: Session = Depends(get_db)
):
    """Marks all notifications for the authenticated user as read."""
    updated = (
        db.query(models.UserNotification)
        .filter(models.UserNotification.user_id == user.id, models.UserNotification.is_read == False)
        .update({"is_read": True}, synchronize_session=False)
    )
    db.commit()
    return {"status": "ok", "updated_count": updated}


# ─────────────────────────────────────────────────────────────────────────────
# DUOLINGO-STYLE RE-ENGAGEMENT & STREAK-SAVER ENGINE ENDPOINTS
# (Must be declared before parameterized /{notification_id} routes)
# ─────────────────────────────────────────────────────────────────────────────

@router.post("/engine/run-evaluations", status_code=status.HTTP_200_OK)
def trigger_reengagement_evaluations(
    dry_run: bool = Query(False, description="Simulate without writing notifications or sending pushes"),
    force: bool = Query(False, description="Bypass quiet hours, minimum spacing intervals, and daily volume limits for testing"),
    user_id: Optional[UUID] = Query(None, description="Target specific user ID (optional)"),
    preferred_tier: Optional[int] = Query(None, description="Force evaluate a specific tier (1=cohort_exam, 2=streak_saver, 3=quickfire_duel, 4=duo_nudge, 5=srs_flashcards, 6=course_progress, 7=leaderboard_shift, 8=objective_quest, 9=broken_streak_recovery, 10=reengagement/new_courses)"),
    category: Optional[str] = Query(None, description="Filter/target specific category, e.g. cohort_exam, streak_warning, quickfire_duel, duo_nudge, srs_flashcards, course_progress, leaderboard_shift, objective_quest, broken_streak_recovery, reengagement, new_courses"),
    current_user: models.User = Depends(auth.get_current_user),
    db: Session = Depends(get_db)
):
    """
    Evaluates users for Duolingo-style re-engagement, streak decay warnings,
    duo partner accountability, course in-progress nudges, and new courses discovery.
    If invoked by a learner, scopes evaluation safely to that user.
    Admins can trigger system-wide evaluations or target specific users.
    """
    from services.reengagement_engine import evaluate_and_dispatch_nudges

    # Learner scope restriction
    target_id = user_id
    user_role = str(getattr(current_user, "role", "")).lower()
    if "admin" not in user_role:
        target_id = current_user.id

    stats = evaluate_and_dispatch_nudges(
        db=db,
        force=force,
        dry_run=dry_run,
        target_user_id=target_id,
        preferred_tier=preferred_tier,
        category=category,
    )
    return {
        "status": "success",
        "dry_run": dry_run,
        "force": force,
        "stats": stats,
    }


@router.get("/engine/preview", status_code=status.HTTP_200_OK)
def preview_my_reengagement_nudge(
    preferred_tier: Optional[int] = Query(None, description="Force preview of specific tier (1 to 10)"),
    category: Optional[str] = Query(None, description="Filter preview to specific category"),
    current_user: models.User = Depends(auth.get_current_user),
    db: Session = Depends(get_db)
):
    """
    Preview what quirky notification the current user would receive right now
    based on their current streak, duo partnerships, in-progress courses, and study activity.
    """
    from services.reengagement_engine import evaluate_and_dispatch_nudges
    stats = evaluate_and_dispatch_nudges(
        db=db,
        force=True,
        dry_run=True,
        target_user_id=current_user.id,
        preferred_tier=preferred_tier,
        category=category,
    )
    records = stats.get("dispatched_records", [])
    preview = records[0] if records else None
    return {
        "has_nudge": preview is not None,
        "nudge": preview,
        "context": {
            "streak": current_user.streak,
            "last_login_date": current_user.last_login_date.isoformat() if current_user.last_login_date else None,
        }
    }




# ─────────────────────────────────────────────────────────────────────────────
# MONTHLY LEARNING RECAP & EMAIL PREFERENCES ENDPOINTS
# ─────────────────────────────────────────────────────────────────────────────

@router.get("/monthly-recap", status_code=status.HTTP_200_OK)
def get_monthly_recap(
    request: Request,
    period: Optional[str] = Query(None, description="YYYY-MM or 'current'"),
    token: Optional[str] = Query(None, description="Signed email recap link token"),
    db: Session = Depends(get_db),
):
    """Returns structured monthly learning recap data & available periods."""
    from services.monthly_recap_service import (
        compute_user_monthly_recap,
        get_available_recap_periods,
    )

    user, tok_payload = _resolve_user_from_bearer_or_token(request, db, token, "monthly_recap")
    eff_period = period or (tok_payload.get("period") if tok_payload else None)
    recap = compute_user_monthly_recap(db, user, period=eff_period)
    return {
        "recap": recap,
        "available_periods": get_available_recap_periods(count=6),
    }


@router.get("/monthly-recap/{period}/chart.png", status_code=status.HTTP_200_OK)
def get_monthly_recap_chart_png(
    period: str,
    token: str = Query(..., description="Signed email recap link token"),
    db: Session = Depends(get_db),
):
    """Renders high-DPI PNG chart card for Gmail/Apple Mail/Outlook embedding."""
    from services.monthly_recap_service import (
        compute_user_monthly_recap,
        render_monthly_recap_chart_png,
    )
    from services.retention_email_service import verify_retention_token

    try:
        payload = verify_retention_token(token, "monthly_recap")
        uid = UUID(str(payload["sub"]))
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid or expired chart token.")

    user = db.query(models.User).filter(models.User.id == uid).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found.")

    recap = compute_user_monthly_recap(db, user, period=period)
    png_bytes = render_monthly_recap_chart_png(recap)
    return Response(
        content=png_bytes,
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@router.post("/monthly-recap/send-me", status_code=status.HTTP_200_OK)
def send_my_monthly_recap_email(
    period: Optional[str] = Query(None, description="YYYY-MM or 'current'"),
    current_user: models.User = Depends(auth.get_current_user),
    db: Session = Depends(get_db),
):
    """Immediately emails the authenticated learner their own Monthly Learning Recap."""
    from services.monthly_recap_service import (
        compute_user_monthly_recap,
        send_monthly_recap_email_for_user,
    )

    uid_str = str(current_user.id)
    now_mono = _time.monotonic()
    last_sent = _RECAP_SEND_COOLDOWN.get(uid_str, 0.0)
    if now_mono - last_sent < 120.0:
        raise HTTPException(
            status_code=429,
            detail="Please wait a couple minutes before sending another recap email.",
        )

    eff_period = period
    if not eff_period:
        last_recap = compute_user_monthly_recap(db, current_user, period=None)
        if not last_recap.get("has_activity"):
            curr_recap = compute_user_monthly_recap(db, current_user, period="current")
            if curr_recap.get("has_activity"):
                eff_period = "current"

    sent, recap = send_monthly_recap_email_for_user(
        db, current_user, period=eff_period, notify_in_app=False
    )
    if not sent:
        raise HTTPException(status_code=502, detail="Could not send recap email right now. Please try again.")

    _RECAP_SEND_COOLDOWN[uid_str] = now_mono
    return {
        "success": True,
        "period": recap["period"],
        "month_label": recap["month_label"],
        "email": _mask_email(current_user.email or ""),
        "message": f"Sent your {recap['month_label']} Learning Recap to {current_user.email}.",
    }


@router.get("/email-preferences", status_code=status.HTTP_200_OK)
def get_email_preferences(
    request: Request,
    token: Optional[str] = Query(None),
    db: Session = Depends(get_db),
):
    """Gets the learner's email reminder preference (via signed link token or Bearer auth)."""
    user, _ = _resolve_user_from_bearer_or_token(request, db, token, "email_prefs")
    return {
        "email": _mask_email(user.email or ""),
        "first_name": user.first_name or "Learner",
        "mode": getattr(user, "email_nudges_mode", "all") or "all",
    }


@router.post("/email-preferences", status_code=status.HTTP_200_OK)
def update_email_preferences(
    request: Request,
    payload: EmailPrefsPayload,
    token: Optional[str] = Query(None),
    db: Session = Depends(get_db),
):
    """Updates email reminder mode: 'all' or 'essential_only' (exams & monthly recap only)."""
    mode = (payload.mode or "").strip().lower()
    if mode not in ("all", "essential_only"):
        raise HTTPException(status_code=400, detail="Mode must be 'all' or 'essential_only'.")

    user, _ = _resolve_user_from_bearer_or_token(request, db, token, "email_prefs")
    user.email_nudges_mode = mode
    db.commit()
    return {
        "success": True,
        "mode": mode,
        "message": (
            "Updated: You'll receive smart study nudges (max 2/week), cohort exams, and monthly recaps."
            if mode == "all"
            else "Updated: You'll only receive cohort exam alerts and monthly learning recaps."
        ),
    }


@router.put("/{notification_id}/read", status_code=status.HTTP_200_OK)
def mark_notification_as_read(
    notification_id: UUID,
    user = Depends(auth.get_current_user),
    db: Session = Depends(get_db)
):
    """Marks a single notification as read."""
    notif = (
        db.query(models.UserNotification)
        .filter(models.UserNotification.id == notification_id, models.UserNotification.user_id == user.id)
        .first()
    )
    if not notif:
        raise HTTPException(status_code=404, detail="Notification not found")

    notif.is_read = True
    db.commit()
    return {"status": "ok", "id": str(notif.id)}
