"""
retention_email_service.py
──────────────────────────────────────────────────────────────────────────────
Mandatory, Non-Spam Email Re-Engagement & Signed Preferences Service for Nu Age.

Features:
1. Stateless JWT signing & verification for email-linked routes:
   - purpose="email_prefs"   -> /email-preferences?token=...
   - purpose="monthly_recap" -> /recap/YYYY-MM?token=... & chart.png?token=...
2. Exact web portal deep-link mapping (mirrors notification-routes.ts).
3. Strict anti-spam gating:
   - Urgent Cohort Exams (<24h): always allowed (12h spacing, immune to essential_only).
   - High-value casual nudges (quickfire_duel, 5d+ streak_warning, idle course_progress,
     reengagement on days 3/7/14):
     * Honors user.email_nudges_mode == 'essential_only'
     * 30-day quiet guard (auto-pauses casual nudges for cold accounts)
     * Strict 72-hour cooldown (max ~2 emails/week)
4. Clean, Gmail/Outlook-safe table-based HTML templates in Nu Age brand palette.
"""

import html as _html
import os
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Optional
from urllib.parse import quote
from uuid import UUID

from jose import JWTError, jwt
from sqlalchemy.orm import Session

import models
from services import auth
from services.email_service import send_email

PORTAL_URL = os.getenv("PORTAL_BASE_URL", "https://learn.nu-age.com.ng").rstrip("/")
API_BASE_URL = os.getenv("API_BASE_URL", "https://api.nu-age.name.ng").rstrip("/")


# ─────────────────────────────────────────────────────────────────────────────
# 1. STATELESS RETENTION JWT HELPERS
# ─────────────────────────────────────────────────────────────────────────────

def create_retention_token(
    user_id: UUID | str,
    purpose: str,
    extra: Optional[Dict[str, Any]] = None,
    expires_days: int = 45,
) -> str:
    """Signs a short-scope JWT token for email preference or monthly recap links."""
    exp = datetime.now(timezone.utc) + timedelta(days=expires_days)
    payload: Dict[str, Any] = {
        "sub": str(user_id),
        "type": purpose,
        "exp": exp,
    }
    if extra:
        payload.update(extra)
    return jwt.encode(payload, auth.key, algorithm=auth.ALGORITHM)


def verify_retention_token(token: str, expected_purpose: str) -> Dict[str, Any]:
    """Decodes and validates a retention JWT token."""
    try:
        payload = jwt.decode(token, auth.key, algorithms=[auth.ALGORITHM])
    except JWTError as ex:
        raise ValueError(f"Invalid or expired token: {ex}")
    if payload.get("type") != expected_purpose:
        raise ValueError("Token purpose mismatch.")
    if not payload.get("sub"):
        raise ValueError("Token missing subject.")
    return payload


def build_email_prefs_url(user_id: UUID | str) -> str:
    tok = create_retention_token(user_id, "email_prefs", expires_days=90)
    return f"{PORTAL_URL}/email-preferences?token={quote(tok, safe='')}"


# ─────────────────────────────────────────────────────────────────────────────
# 2. WEB PORTAL DEEP-LINK MAPPER
# ─────────────────────────────────────────────────────────────────────────────

def build_portal_deep_link(
    action_route: Optional[str],
    category: Optional[str],
    data_payload: Optional[Dict[str, Any]],
) -> str:
    """Maps backend/Flet action_route + payload into a valid learn.nu-age.com.ng URL."""
    payload = data_payload or {}
    cat = (category or "").lower()
    p_type = str(payload.get("type") or "").lower()
    raw = (action_route or "").strip()

    challenge_id = payload.get("challenge_id") or payload.get("duel_id")
    if challenge_id and ("duel" in cat or "duel" in p_type or "challenge" in p_type):
        return f"{PORTAL_URL}/self-study/duel/{quote(str(challenge_id), safe='')}"

    cohort_id = payload.get("cohort_id")
    exam_id = payload.get("exam_id")
    org_id = payload.get("organisation_id") or payload.get("org_id")
    if cohort_id and exam_id and org_id:
        return (
            f"{PORTAL_URL}/cohorts/{quote(str(cohort_id), safe='')}"
            f"/exams/{quote(str(exam_id), safe='')}?org_id={quote(str(org_id), safe='')}"
        )
    if cohort_id and ("cohort" in cat or "exam" in cat or "cohort" in p_type):
        return f"{PORTAL_URL}/cohorts/{quote(str(cohort_id), safe='')}"

    course_id = payload.get("course_id")
    lesson_id = payload.get("lesson_id")
    if course_id and (cat == "new_courses" or p_type == "new_course_discovery"):
        return f"{PORTAL_URL}/courses/{quote(str(course_id), safe='')}"
    if course_id and (cat == "course_progress" or p_type == "lesson_resumption"):
        base = f"{PORTAL_URL}/courses/{quote(str(course_id), safe='')}/view"
        if lesson_id:
            return f"{base}?lesson={quote(str(lesson_id), safe='')}"
        return base

    if cat in ("objective_quest", "objective_completed") or "objective" in p_type:
        return f"{PORTAL_URL}/leaderboards?tab=objectives"
    if cat == "leaderboard_shift":
        return f"{PORTAL_URL}/leaderboards"
    if cat == "duo_nudge" or p_type == "duo_accountability":
        return f"{PORTAL_URL}/self-study?tab=duo"

    if raw:
        path_part, _, query_part = raw.partition("?")
        if path_part in ("/study", "/self_study", "/self-study"):
            q_low = query_part.lower()
            if "tab=leaderboard" in q_low:
                return f"{PORTAL_URL}/leaderboards"
            if "tab=objectives" in q_low:
                return f"{PORTAL_URL}/leaderboards?tab=objectives"
            return f"{PORTAL_URL}/self-study" + (f"?{query_part}" if query_part else "")
        if path_part == "/network" and ("challenges" in query_part.lower() or "partners" in query_part.lower()):
            return f"{PORTAL_URL}/self-study?tab=duo"
        if path_part.startswith("/"):
            return f"{PORTAL_URL}{raw}"

    return f"{PORTAL_URL}/dashboard"


# ─────────────────────────────────────────────────────────────────────────────
# 3. BRANDED EMAIL HTML BUILDER (GMAIL / OUTLOOK SAFE)
# ─────────────────────────────────────────────────────────────────────────────

def _clean_credits_copy(text: str) -> str:
    return (text or "").replace("Nu-Coins", "Nu Credits").replace("Nu-Coin", "Nu Credit")


def _find_top_unfinished_lesson(db: Session, user_id: UUID) -> Optional[Dict[str, Any]]:
    """Finds the learner's highest-progress unfinished course and next exact lesson."""
    enr = (
        db.query(models.Enrollment)
        .filter(models.Enrollment.student_id == user_id, models.Enrollment.progress < 100.0)
        .order_by(models.Enrollment.progress.desc(), models.Enrollment.enrolled_at.desc())
        .first()
    )
    if not enr:
        return None
    course = db.query(models.Course).filter(models.Course.id == enr.course_id).first()
    if not course:
        return None

    done_ids = {
        r[0]
        for r in db.query(models.LessonProgress.lesson_id)
        .filter(models.LessonProgress.student_id == user_id, models.LessonProgress.course_id == course.id)
        .all()
    }
    ordered_lessons = (
        db.query(models.Lesson)
        .join(models.Module, models.Lesson.module_id == models.Module.id)
        .filter(models.Module.course_id == course.id)
        .order_by(models.Module.order_index.asc(), models.Lesson.order_index.asc())
        .all()
    )
    if not ordered_lessons:
        return None
    next_lesson = next((l for l in ordered_lessons if l.id not in done_ids), None)
    if not next_lesson:
        return None

    total = len(ordered_lessons)
    done = len(done_ids)
    pct = round((done / total) * 100) if total else 0
    return {
        "course_id": str(course.id),
        "course_title": course.name,
        "lesson_id": str(next_lesson.id),
        "lesson_title": next_lesson.title,
        "completed": done,
        "total": total,
        "progress_pct": pct,
        "url": f"{PORTAL_URL}/courses/{quote(str(course.id), safe='')}/view?lesson={quote(str(next_lesson.id), safe='')}",
    }


def _build_reengagement_email_html(
    first_name: str,
    eyebrow: str,
    headline: str,
    body_text: str,
    cta_label: str,
    cta_url: str,
    prefs_url: str,
    reason_note: str,
    progress_info: Optional[Dict[str, Any]] = None,
) -> str:
    safe_name = _html.escape(first_name or "Learner")
    safe_eyebrow = _html.escape(eyebrow)
    safe_headline = _html.escape(headline)
    safe_body = _html.escape(body_text)
    safe_cta = _html.escape(cta_label)
    safe_url = _html.escape(cta_url, quote=True)
    safe_prefs = _html.escape(prefs_url, quote=True)
    safe_reason = _html.escape(reason_note)

    progress_block = ""
    if progress_info:
        p_course = _html.escape(str(progress_info.get("course_title") or "Your Course"))
        p_lesson = _html.escape(str(progress_info.get("lesson_title") or "Next Lesson"))
        p_pct = max(0, min(100, int(progress_info.get("progress_pct") or 0)))
        p_done = int(progress_info.get("completed") or 0)
        p_total = int(progress_info.get("total") or 0)
        progress_block = f"""
              <tr>
                <td style="padding:0 32px 22px 32px;">
                  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="background:#F4F8F4;border:1px solid #DCE7DC;border-radius:12px;">
                    <tr>
                      <td style="padding:16px 18px;">
                        <p style="margin:0 0 4px 0;font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:0.6px;color:#146C2E;">Up next in {p_course}</p>
                        <p style="margin:0 0 10px 0;font-size:14px;font-weight:700;color:#142315;">{p_lesson}</p>
                        <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="background:#DDE7DD;border-radius:99px;height:7px;">
                          <tr>
                            <td width="{max(4, p_pct)}%" style="background:#146C2E;border-radius:99px;height:7px;font-size:0;line-height:0;">&nbsp;</td>
                            <td width="{max(0, 100 - max(4, p_pct))}%" style="font-size:0;line-height:0;">&nbsp;</td>
                          </tr>
                        </table>
                        <p style="margin:7px 0 0 0;font-size:11.5px;color:#4F6351;">{p_done} of {p_total} lessons complete ({p_pct}%)</p>
                      </td>
                    </tr>
                  </table>
                </td>
              </tr>"""

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{safe_headline}</title>
</head>
<body style="margin:0;padding:0;background-color:#F4F7F4;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;color:#142315;">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="background-color:#F4F7F4;padding:28px 14px;">
    <tr>
      <td align="center">
        <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="max-width:560px;background-color:#FFFFFF;border:1px solid #DFE7DF;border-radius:16px;overflow:hidden;">
          <tr>
            <td style="height:5px;background:#035800;font-size:0;line-height:0;">&nbsp;</td>
          </tr>
          <tr>
            <td style="padding:26px 32px 12px 32px;">
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">
                <tr>
                  <td style="vertical-align:middle;">
                    <span style="font-size:17px;font-weight:900;letter-spacing:-0.3px;color:#035800;">Nu Age</span>
                  </td>
                  <td align="right" style="vertical-align:middle;">
                    <span style="display:inline-block;padding:4px 10px;background:#EDF5ED;border-radius:99px;font-size:10.5px;font-weight:700;color:#146C2E;text-transform:uppercase;letter-spacing:0.5px;">{safe_eyebrow}</span>
                  </td>
                </tr>
              </table>
            </td>
          </tr>
          <tr>
            <td style="padding:8px 32px 18px 32px;">
              <p style="margin:0 0 8px 0;font-size:14px;color:#4F6351;">Hi {safe_name},</p>
              <h1 style="margin:0 0 12px 0;font-size:21px;line-height:1.3;font-weight:800;color:#112012;">{safe_headline}</h1>
              <p style="margin:0;font-size:14.5px;line-height:1.6;color:#334635;">{safe_body}</p>
            </td>
          </tr>
          {progress_block}
          <tr>
            <td style="padding:0 32px 28px 32px;">
              <table role="presentation" cellpadding="0" cellspacing="0" border="0">
                <tr>
                  <td style="background:#035800;border-radius:10px;">
                    <a href="{safe_url}" target="_blank" style="display:inline-block;padding:12px 24px;font-size:14px;font-weight:700;color:#FFFFFF;text-decoration:none;">{safe_cta}</a>
                  </td>
                </tr>
              </table>
            </td>
          </tr>
          <tr>
            <td style="padding:18px 32px 22px 32px;background:#F8FAF8;border-top:1px solid #E4ECE4;">
              <p style="margin:0 0 6px 0;font-size:11.5px;line-height:1.5;color:#627564;">{safe_reason}</p>
              <p style="margin:0;font-size:11.5px;color:#627564;">
                <a href="{safe_prefs}" style="color:#146C2E;text-decoration:underline;font-weight:600;">Switch to Cohort Exams &amp; Monthly Recap only</a>
              </p>
            </td>
          </tr>
        </table>
      </td>
    </tr>
  </table>
</body>
</html>"""


# ─────────────────────────────────────────────────────────────────────────────
# 4. ELIGIBILITY & DISPATCH (STRICT 72H CAP, 30-DAY QUIET GUARD)
# ─────────────────────────────────────────────────────────────────────────────

def maybe_send_reengagement_email(
    db: Session,
    user: models.User,
    chosen: Dict[str, Any],
    today_wat: date,
) -> bool:
    """
    Sends a crisp, non-spam email for high-value retention triggers only.
    Returns True if an email was sent.
    """
    if not user or not getattr(user, "email", None):
        return False
    if getattr(user, "is_verified", True) is False:
        return False

    cat = str(chosen.get("category") or "").lower()
    payload = dict(chosen.get("data_payload") or {})
    now_utc = datetime.now(timezone.utc)

    last_email_at = getattr(user, "last_reengagement_email_at", None)
    if last_email_at and last_email_at.tzinfo is None:
        last_email_at = last_email_at.replace(tzinfo=timezone.utc)

    # Calculate inactivity days
    last_login = getattr(user, "last_login_date", None)
    if last_login:
        absent_days = (today_wat - last_login).days
    elif getattr(user, "created_at", None):
        c_at = user.created_at
        if c_at.tzinfo is None:
            c_at = c_at.replace(tzinfo=timezone.utc)
        absent_days = (now_utc - c_at).days
    else:
        absent_days = 0

    is_urgent_exam = cat == "cohort_exam"

    if is_urgent_exam:
        # Urgent cohort exams ignore essential_only & 72h cap, but keep 12h dedup
        if last_email_at and (now_utc - last_email_at).total_seconds() < 12 * 3600:
            return False
    else:
        # Only allow high-value categories
        if cat not in ("quickfire_duel", "streak_warning", "course_progress", "reengagement"):
            return False
        if getattr(user, "email_nudges_mode", "all") == "essential_only":
            return False
        # 30-day quiet guard protects SES/Resend reputation on cold accounts
        if absent_days > 30:
            return False
        # Strict 72h cooldown (max ~2 emails per week)
        if last_email_at and (now_utc - last_email_at).total_seconds() < 72 * 3600:
            return False

        if cat == "streak_warning":
            streak_val = int(payload.get("streak") or getattr(user, "streak", 0) or 0)
            if streak_val < 5:
                return False

        if cat == "course_progress":
            # Send if idle 2+ days OR web-only user (no mobile push tokens)
            has_push_token = (
                db.query(models.DeviceToken.id)
                .filter(models.DeviceToken.user_id == user.id)
                .first()
                is not None
            )
            if absent_days < 2 and has_push_token:
                return False

        if cat == "reengagement":
            if absent_days not in (3, 7, 14):
                return False

    first_name = (getattr(user, "first_name", None) or "Learner").strip()
    title_clean = _clean_credits_copy(str(chosen.get("title") or "Continue learning on Nu Age"))
    body_clean = _clean_credits_copy(str(chosen.get("body") or "Pick up right where you left off."))
    cta_url = build_portal_deep_link(chosen.get("action_route"), cat, payload)
    prefs_url = build_email_prefs_url(user.id)
    progress_info = None

    if is_urgent_exam:
        eyebrow = "Cohort Exam"
        cta_label = "Open Cohort Exam →"
        reason_note = "You received this essential alert because you are enrolled in a cohort with an active exam closing soon."
    elif cat == "quickfire_duel":
        eyebrow = "Quickfire Duel"
        challenger = payload.get("challenger_name") or "a classmate"
        cta_label = f"Play Duel vs {challenger} →"
        reason_note = "Sent because a study partner completed their duel round and is waiting for your turn (max 1 email every 72h)."
    elif cat == "streak_warning":
        streak_val = int(payload.get("streak") or getattr(user, "streak", 0) or 0)
        eyebrow = f"{streak_val}-Day Streak"
        progress_info = _find_top_unfinished_lesson(db, user.id)
        if progress_info:
            cta_url = progress_info["url"]
            cta_label = "Save Streak (1 Quick Lesson) →"
        else:
            cta_label = "Save My Streak Now →"
        reason_note = "Sent to protect streaks of 5+ days (max 1 email every 72h)."
    elif cat == "course_progress":
        eyebrow = "Course Resume"
        progress_info = _find_top_unfinished_lesson(db, user.id)
        if progress_info:
            cta_url = progress_info["url"]
            l_title = str(progress_info["lesson_title"])
            short_title = (l_title[:28] + "...") if len(l_title) > 30 else l_title
            cta_label = f"Resume: {short_title} →"
        else:
            cta_label = "Resume Course →"
        reason_note = "Sent at most once every 72 hours when you have an unfinished lesson waiting."
    else:
        eyebrow = "Pick Back Up"
        progress_info = _find_top_unfinished_lesson(db, user.id)
        if progress_info:
            cta_url = progress_info["url"]
            body_clean = (
                f"It's been {absent_days} days since your last session. "
                f"Your next step in {progress_info['course_title']} takes only a few minutes."
            )
            cta_label = "Jump Back In →"
        else:
            cta_label = "Open Nu Age →"
        reason_note = "Sent only on Day 3, 7, or 14 of inactivity (pauses automatically after 30 days)."

    html_body = _build_reengagement_email_html(
        first_name=first_name,
        eyebrow=eyebrow,
        headline=title_clean,
        body_text=body_clean,
        cta_label=cta_label,
        cta_url=cta_url,
        prefs_url=prefs_url,
        reason_note=reason_note,
        progress_info=progress_info,
    )

    try:
        ok = send_email(to=user.email, subject=title_clean, html=html_body)
        if ok is not False:
            user.last_reengagement_email_at = now_utc
            db.commit()
            return True
    except Exception as ex:
        print(f"[retention_email_service] Email dispatch warning for {user.id}: {ex}")
    return False
