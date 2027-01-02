"""
monthly_recap_service.py
──────────────────────────────────────────────────────────────────────────────
Thoughtful, Graphical End-of-Month Learning Summary Engine for Nu Age.

Generates:
1. Real per-user monthly learning analytics (lessons, consistency heatmap,
   weekly rhythm, peak study day/time window, course & subject mastery,
   assessments, duels, Duo partner, Nu Credits, badges, MoM delta).
2. Warm, humanized reflection grounded strictly in the student's actual data
   (zero generic AI filler, zero API token cost).
3. High-DPI 1120×560 PNG editorial chart card via Pillow for Gmail/Apple Mail/
   Outlook (since email clients strip SVG & Canvas).
4. Smart split email batch dispatcher (runs 1st of month @ 9:00 AM WAT):
   - Active students (1+ actions): full graphical recap + web link.
   - 0-activity students (active/created within 60d): short fresh-start note
     pointing to one 3-minute next lesson (never depressing empty zero-charts).
"""

import calendar
import html as _html
import io
import os
from collections import Counter
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote
from uuid import UUID

import pytz
from PIL import Image, ImageDraw, ImageFont
from sqlalchemy import func, or_
from sqlalchemy.orm import Session, joinedload

import models
from services.email_service import send_email
from services.notifications import dispatch_notification
from services.retention_email_service import (
    API_BASE_URL,
    PORTAL_URL,
    build_email_prefs_url,
    create_retention_token,
)

WAT_TZ = pytz.timezone("Africa/Lagos")
WEEKDAY_NAMES = [
    "Mondays",
    "Tuesdays",
    "Wednesdays",
    "Thursdays",
    "Fridays",
    "Saturdays",
    "Sundays",
]


# ─────────────────────────────────────────────────────────────────────────────
# 1. PERIOD & TIMEZONE HELPERS
# ─────────────────────────────────────────────────────────────────────────────

def _month_bounds_utc(year: int, month: int) -> Tuple[date, date, datetime, datetime]:
    days_in_month = calendar.monthrange(year, month)[1]
    start_d = date(year, month, 1)
    end_d = date(year, month, days_in_month)
    next_month = date(year + (1 if month == 12 else 0), 1 if month == 12 else month + 1, 1)
    start_utc = WAT_TZ.localize(datetime.combine(start_d, time.min)).astimezone(timezone.utc)
    end_utc = WAT_TZ.localize(datetime.combine(next_month, time.min)).astimezone(timezone.utc)
    return start_d, end_d, start_utc, end_utc


def resolve_recap_period(period_str: Optional[str] = None) -> Tuple[str, date, date, datetime, datetime]:
    """
    Resolves 'YYYY-MM' (or 'current') into (period, start_date, end_date, start_utc, end_utc).
    Defaults to the most recently completed calendar month in WAT.
    """
    now_wat = datetime.now(WAT_TZ).date()
    if period_str and period_str.strip().lower() == "current":
        year, month = now_wat.year, now_wat.month
    elif period_str:
        clean = period_str.strip()
        try:
            parts = clean.split("-")
            year = int(parts[0])
            month = int(parts[1])
            if not (1 <= month <= 12 and 2020 <= year <= 2100):
                raise ValueError("Out of range")
        except Exception:
            # Fall back to last completed month
            if now_wat.month == 1:
                year, month = now_wat.year - 1, 12
            else:
                year, month = now_wat.year, now_wat.month - 1
    else:
        if now_wat.month == 1:
            year, month = now_wat.year - 1, 12
        else:
            year, month = now_wat.year, now_wat.month - 1

    start_d, end_d, start_utc, end_utc = _month_bounds_utc(year, month)
    return f"{year:04d}-{month:02d}", start_d, end_d, start_utc, end_utc


def get_available_recap_periods(count: int = 6) -> List[Dict[str, str]]:
    """Returns recent periods (most recently completed first, plus current month option)."""
    now_wat = datetime.now(WAT_TZ).date()
    items: List[Dict[str, str]] = []
    # Add completed past months first
    y, m = now_wat.year, now_wat.month
    for i in range(count):
        if i == 0:
            label = f"{calendar.month_abbr[m]} {y} (So far)"
            items.append({"period": f"{y:04d}-{m:02d}", "label": label, "is_current": "true"})
        else:
            label = f"{calendar.month_abbr[m]} {y}"
            items.append({"period": f"{y:04d}-{m:02d}", "label": label, "is_current": "false"})
        if m == 1:
            y, m = y - 1, 12
        else:
            m -= 1
    return items


def _to_wat(dt: Optional[datetime]) -> Optional[datetime]:
    if not dt:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(WAT_TZ)


def _window_label(hour: int) -> str:
    if 5 <= hour < 12:
        return "mornings"
    if 12 <= hour < 17:
        return "afternoons"
    if 17 <= hour < 22:
        return "evenings"
    return "late nights"


def _singular_day(wd: Optional[str]) -> Optional[str]:
    if not wd:
        return wd
    return wd[:-1] if wd.endswith("s") else wd


# ─────────────────────────────────────────────────────────────────────────────
# 2. HUMANIZED REFLECTION BUILDER
# ─────────────────────────────────────────────────────────────────────────────

def _build_humanized_reflection(
    first_name: str,
    month_name: str,
    has_activity: bool,
    active_days: int,
    lessons_completed: int,
    lessons_delta: int,
    peak_weekday: Optional[str],
    peak_window: Optional[str],
    top_course: Optional[Dict[str, Any]],
    closest_cert: Optional[Dict[str, Any]],
    assessments_taken: int,
    avg_assessment_pct: Optional[float],
    duels_won: int,
    duo_partner_name: Optional[str],
) -> Dict[str, str]:
    name = (first_name or "there").strip()
    if not has_activity:
        if top_course and top_course.get("next_lesson_title"):
            return {
                "headline": f"A clean slate for the new month, {name}",
                "body": (
                    f"{month_name} was quiet, and that happens to everyone during busy weeks. "
                    f"Whenever you're ready, your next step in {top_course['title']} "
                    f"('{top_course['next_lesson_title']}') only takes a few minutes."
                ),
                "next_step": f"Restart with '{top_course['next_lesson_title']}' to build your Day 1 momentum.",
            }
        return {
            "headline": f"A clean slate for the new month, {name}",
            "body": (
                f"{month_name} was quiet, and that's completely fine. "
                "Pick one topic you've been curious about and knock out a single short lesson today."
            ),
            "next_step": "Browse Courses or launch a 60-second practice set in Self-Study.",
        }

    sentences: List[str] = []

    if active_days >= 2 and peak_weekday and peak_window:
        sentences.append(
            f"You showed up on {active_days} different days in {month_name}, "
            f"doing your most consistent work on {_singular_day(peak_weekday)} {peak_window}."
        )
    elif active_days == 1:
        sentences.append(f"You carved out study time in {month_name} and got the ball rolling.")
    else:
        sentences.append(f"You kept your learning moving in {month_name}.")

    if top_course:
        c_title = top_course["title"]
        c_l = int(top_course.get("lessons_this_month") or 0)
        c_pct = int(top_course.get("progress_pct") or 0)
        if top_course.get("completed_this_month"):
            sentences.append(f"Biggest win: you crossed 100% and completed {c_title}.")
        elif c_l > 0:
            word = "lesson" if c_l == 1 else "lessons"
            sentences.append(
                f"Most of your focus went into {c_title}, where you finished {c_l} {word} and reached {c_pct}%."
            )

    if assessments_taken > 0 and avg_assessment_pct is not None:
        a_word = "assessment" if assessments_taken == 1 else "assessments"
        sentences.append(
            f"Across {assessments_taken} {a_word}, you averaged {round(avg_assessment_pct)}%."
        )
    elif duels_won > 0 and duo_partner_name:
        d_word = "duel" if duels_won == 1 else "duels"
        sentences.append(
            f"You also stayed sharp with {duo_partner_name} and won {duels_won} {d_word}."
        )
    elif duo_partner_name:
        sentences.append(f"Keep leaning on your study rhythm with {duo_partner_name} this month.")

    if lessons_delta > 0 and lessons_completed > lessons_delta:
        headline = f"You beat last month by {lessons_delta} lessons, {name}"
    elif active_days >= 12:
        headline = f"Serious consistency in {month_name}, {name}"
    elif top_course and top_course.get("completed_this_month"):
        headline = f"You finished {top_course['title']}!"
    else:
        headline = f"Here's how {month_name} looked for you, {name}"

    if closest_cert and int(closest_cert.get("remaining_lessons") or 0) <= 6:
        rem = int(closest_cert["remaining_lessons"])
        l_word = "lesson" if rem == 1 else "lessons"
        next_step = (
            f"You're only {rem} {l_word} away from earning your verified certificate in "
            f"{closest_cert['title']}."
        )
    elif top_course and top_course.get("next_lesson_title"):
        next_step = (
            f"Pick right back up in {top_course['title']} with '{top_course['next_lesson_title']}'."
        )
    elif peak_weekday and peak_window:
        next_step = f"Protect one {peak_weekday[:-1]} {peak_window[:-1]} block this week to keep your rhythm going."
    else:
        next_step = "Aim for 2 short sessions this week to build steady momentum."

    return {
        "headline": headline,
        "body": " ".join(sentences),
        "next_step": next_step,
    }


# ─────────────────────────────────────────────────────────────────────────────
# 3. FULL MONTHLY RECAP DATA MINER
# ─────────────────────────────────────────────────────────────────────────────

def compute_user_monthly_recap(
    db: Session,
    user: models.User,
    period: Optional[str] = None,
) -> Dict[str, Any]:
    """Computes the full structured monthly learning recap for one user."""
    resolved_period, start_d, end_d, start_utc, end_utc = resolve_recap_period(period)
    year, month = start_d.year, start_d.month
    days_in_month = (end_d - start_d).days + 1
    month_name = calendar.month_name[month]
    month_label = f"{month_name} {year}"

    # Previous month bounds for MoM comparison
    prev_y, prev_m = (year - 1, 12) if month == 1 else (year, month - 1)
    _, _, prev_start_utc, prev_end_utc = _month_bounds_utc(prev_y, prev_m)

    u_id = user.id
    daily_actions: Counter = Counter()
    daily_minutes: Counter = Counter()
    weekday_counter: Counter = Counter()
    window_counter: Counter = Counter()
    subject_counter: Counter = Counter()
    course_month_lessons: Counter = Counter()

    def _record_event(ts: Optional[datetime], mins: int = 4, category_name: Optional[str] = None):
        wat_dt = _to_wat(ts)
        if not wat_dt:
            return
        d_num = wat_dt.day
        daily_actions[d_num] += 1
        daily_minutes[d_num] += mins
        weekday_counter[wat_dt.weekday()] += 1
        window_counter[_window_label(wat_dt.hour)] += 1
        if category_name:
            subject_counter[category_name] += 1

    # 1. Lessons completed this month
    lp_rows = (
        db.query(
            models.LessonProgress.completed_at,
            models.LessonProgress.course_id,
            models.Lesson.type,
            models.Course.name,
            models.Category.name,
        )
        .join(models.Lesson, models.Lesson.id == models.LessonProgress.lesson_id)
        .join(models.Course, models.Course.id == models.LessonProgress.course_id)
        .outerjoin(models.Category, models.Category.id == models.Course.category_id)
        .filter(
            models.LessonProgress.student_id == u_id,
            models.LessonProgress.completed_at >= start_utc,
            models.LessonProgress.completed_at < end_utc,
        )
        .all()
    )
    lessons_completed = len(lp_rows)
    for completed_at, c_id, l_type, c_name, cat_name in lp_rows:
        mins = 6 if (l_type or "").lower() in ("video", "code_lab") else 4
        _record_event(completed_at, mins=mins, category_name=cat_name or "General")
        course_month_lessons[c_id] += 1

    prev_month_lessons = (
        db.query(func.count(models.LessonProgress.id))
        .filter(
            models.LessonProgress.student_id == u_id,
            models.LessonProgress.completed_at >= prev_start_utc,
            models.LessonProgress.completed_at < prev_end_utc,
        )
        .scalar()
        or 0
    )

    # 2. Assessments (Cohort Exams + Space Quizzes)
    exam_rows = (
        db.query(models.CohortExamSubmission)
        .filter(
            models.CohortExamSubmission.user_id == u_id,
            models.CohortExamSubmission.status.in_(["submitted", "graded", "timed_out", "flagged_violation"]),
            models.CohortExamSubmission.submitted_at >= start_utc,
            models.CohortExamSubmission.submitted_at < end_utc,
        )
        .all()
    )
    quiz_rows = (
        db.query(models.CourseSpaceQuizAttempt)
        .filter(
            models.CourseSpaceQuizAttempt.user_id == u_id,
            models.CourseSpaceQuizAttempt.completed_at >= start_utc,
            models.CourseSpaceQuizAttempt.completed_at < end_utc,
        )
        .all()
    )
    assessment_scores: List[float] = []
    for er in exam_rows:
        assessment_scores.append(float(er.percentage or 0.0))
        mins = max(3, round((er.duration_seconds or 300) / 60))
        _record_event(er.submitted_at, mins=min(45, mins), category_name="Exams")
    for qr in quiz_rows:
        assessment_scores.append(float(qr.percentage or 0.0))
        mins = max(2, round((qr.duration_seconds or 180) / 60))
        _record_event(qr.completed_at, mins=min(30, mins), category_name="Practice Quizzes")

    assessments_taken = len(assessment_scores)
    avg_assessment_pct = round(sum(assessment_scores) / assessments_taken, 1) if assessments_taken else None
    best_assessment_pct = round(max(assessment_scores), 1) if assessment_scores else None

    # 3. Quickfire Duels
    duel_rows = (
        db.query(models.PartnerChallenge)
        .filter(
            or_(
                models.PartnerChallenge.challenger_id == u_id,
                models.PartnerChallenge.challenged_id == u_id,
            ),
            models.PartnerChallenge.created_at >= start_utc,
            models.PartnerChallenge.created_at < end_utc,
        )
        .all()
    )
    duels_played = len(duel_rows)
    duels_won = sum(1 for d in duel_rows if d.winner_id == u_id)
    for d in duel_rows:
        _record_event(d.created_at, mins=5, category_name="Quickfire Duels")

    # 4. Self-Study Materials Created
    mat_rows = (
        db.query(models.StudyMaterial)
        .filter(
            models.StudyMaterial.user_id == u_id,
            models.StudyMaterial.created_at >= start_utc,
            models.StudyMaterial.created_at < end_utc,
        )
        .all()
    )
    study_sets_created = len(mat_rows)
    for m in mat_rows:
        _record_event(m.created_at, mins=8, category_name="Self-Study")

    # 5. Nu Credits Earned & Badges Unlocked
    credits_earned = (
        db.query(func.coalesce(func.sum(models.CoinTransaction.amount), 0))
        .filter(
            models.CoinTransaction.user_id == u_id,
            models.CoinTransaction.amount > 0,
            models.CoinTransaction.created_at >= start_utc,
            models.CoinTransaction.created_at < end_utc,
        )
        .scalar()
        or 0
    )

    badge_rows = (
        db.query(models.UserBadge)
        .options(joinedload(models.UserBadge.badge))
        .filter(
            models.UserBadge.user_id == u_id,
            models.UserBadge.awarded_at >= start_utc,
            models.UserBadge.awarded_at < end_utc,
        )
        .all()
    )
    badges_unlocked = [b.badge.name for b in badge_rows if b.badge and b.badge.name]

    # 6. Duo Study Partner
    partnership = (
        db.query(models.StudyPartnership)
        .options(joinedload(models.StudyPartnership.user_a), joinedload(models.StudyPartnership.user_b))
        .filter(
            models.StudyPartnership.status == "active",
            or_(
                models.StudyPartnership.user_a_id == u_id,
                models.StudyPartnership.user_b_id == u_id,
            ),
        )
        .order_by(models.StudyPartnership.duo_streak.desc())
        .first()
    )
    duo_partner_name = None
    best_duo_streak = 0
    if partnership:
        partner_obj = partnership.user_b if partnership.user_a_id == u_id else partnership.user_a
        duo_partner_name = getattr(partner_obj, "first_name", None) if partner_obj else None
        best_duo_streak = int(partnership.best_duo_streak or partnership.duo_streak or 0)

    # 7. Enrolled courses progress + next lesson + certificate proximity
    enrollments = (
        db.query(models.Enrollment)
        .options(joinedload(models.Enrollment.course).joinedload(models.Course.category))
        .filter(models.Enrollment.student_id == u_id)
        .all()
    )
    enr_course_ids = [e.course_id for e in enrollments if e.course is not None]
    lessons_by_course: Dict[UUID, List[models.Lesson]] = {}
    done_by_course: Dict[UUID, set] = {}

    if enr_course_ids:
        all_les_rows = (
            db.query(models.Module.course_id, models.Lesson)
            .join(models.Lesson, models.Lesson.module_id == models.Module.id)
            .filter(models.Module.course_id.in_(enr_course_ids))
            .order_by(
                models.Module.course_id,
                models.Module.order_index.asc(),
                models.Lesson.order_index.asc(),
            )
            .all()
        )
        for cid, les in all_les_rows:
            lessons_by_course.setdefault(cid, []).append(les)

        all_done_rows = (
            db.query(models.LessonProgress.course_id, models.LessonProgress.lesson_id)
            .filter(
                models.LessonProgress.student_id == u_id,
                models.LessonProgress.course_id.in_(enr_course_ids),
            )
            .all()
        )
        for cid, lid in all_done_rows:
            done_by_course.setdefault(cid, set()).add(lid)

    courses_progress: List[Dict[str, Any]] = []
    for enr in enrollments:
        c = enr.course
        if not c:
            continue
        c_les = lessons_by_course.get(c.id, [])
        done_ids = done_by_course.get(c.id, set())
        total_l = len(c_les)
        done_l = sum(1 for l in c_les if l.id in done_ids)
        pct = round((done_l / total_l) * 100) if total_l > 0 else round(float(enr.progress or 0.0))
        rem_l = max(0, total_l - done_l)
        next_l = next((l for l in c_les if l.id not in done_ids), None)
        l_this_month = int(course_month_lessons.get(c.id, 0))
        completed_this_month = bool(
            enr.completed_at and start_utc <= (enr.completed_at if enr.completed_at.tzinfo else enr.completed_at.replace(tzinfo=timezone.utc)) < end_utc
        ) or (l_this_month > 0 and total_l > 0 and done_l >= total_l)

        courses_progress.append({
            "course_id": str(c.id),
            "title": c.name,
            "category": c.category.name if c.category else "General",
            "lessons_this_month": l_this_month,
            "completed_lessons": done_l,
            "total_lessons": total_l,
            "remaining_lessons": rem_l,
            "progress_pct": pct,
            "has_certificate": bool(getattr(c, "auto_certificate", False)),
            "completed_this_month": completed_this_month,
            "next_lesson_id": str(next_l.id) if next_l else None,
            "next_lesson_title": next_l.title if next_l else None,
            "resume_url": (
                f"{PORTAL_URL}/courses/{quote(str(c.id), safe='')}/view?lesson={quote(str(next_l.id), safe='')}"
                if next_l
                else f"{PORTAL_URL}/courses/{quote(str(c.id), safe='')}/view"
            ),
        })

    # Prioritize courses touched this month, then highest in-progress
    courses_progress.sort(
        key=lambda x: (x["lessons_this_month"], x["progress_pct"] if x["progress_pct"] < 100 else -1),
        reverse=True,
    )

    top_course = courses_progress[0] if courses_progress else None
    cert_candidates = [
        c for c in courses_progress if c["has_certificate"] and c["remaining_lessons"] > 0
    ]
    cert_candidates.sort(key=lambda x: x["remaining_lessons"])
    closest_cert = cert_candidates[0] if cert_candidates else None

    # 8. Daily Consistency Grid & Weekly Rhythm
    daily_counts: List[Dict[str, Any]] = []
    weekly_buckets: Dict[int, Dict[str, int]] = {}
    for d_num in range(1, days_in_month + 1):
        d_obj = date(year, month, d_num)
        acts = int(daily_actions.get(d_num, 0))
        mins = int(daily_minutes.get(d_num, 0))
        daily_counts.append({
            "day": d_num,
            "date": d_obj.isoformat(),
            "weekday": d_obj.weekday(),
            "actions": acts,
            "minutes": mins,
        })
        wk = min(5, ((d_num - 1) // 7) + 1)
        bucket = weekly_buckets.setdefault(wk, {"actions": 0, "minutes": 0})
        bucket["actions"] += acts
        bucket["minutes"] += mins

    weekly_rhythm = [
        {
            "label": f"W{wk}",
            "full_label": f"Week {wk}",
            "actions": weekly_buckets[wk]["actions"],
            "minutes": weekly_buckets[wk]["minutes"],
        }
        for wk in sorted(weekly_buckets.keys())
    ]

    total_subject_acts = sum(subject_counter.values()) or 1
    subject_breakdown = [
        {"category": k, "actions": v, "pct": round((v / total_subject_acts) * 100)}
        for k, v in subject_counter.most_common(5)
    ]

    active_days_count = sum(1 for d in daily_counts if d["actions"] > 0)
    total_focus_minutes = sum(d["minutes"] for d in daily_counts)
    total_actions = lessons_completed + assessments_taken + duels_played + study_sets_created
    has_activity = total_actions > 0

    peak_weekday = WEEKDAY_NAMES[weekday_counter.most_common(1)[0][0]] if weekday_counter else None
    peak_window = window_counter.most_common(1)[0][0] if window_counter else None

    reflection = _build_humanized_reflection(
        first_name=user.first_name,
        month_name=month_name,
        has_activity=has_activity,
        active_days=active_days_count,
        lessons_completed=lessons_completed,
        lessons_delta=lessons_completed - int(prev_month_lessons),
        peak_weekday=peak_weekday,
        peak_window=peak_window,
        top_course=top_course,
        closest_cert=closest_cert,
        assessments_taken=assessments_taken,
        avg_assessment_pct=avg_assessment_pct,
        duels_won=duels_won,
        duo_partner_name=duo_partner_name,
    )

    return {
        "period": resolved_period,
        "month_name": month_name,
        "year": year,
        "month_label": month_label,
        "first_day_weekday": start_d.weekday(),  # 0=Mon .. 6=Sun
        "days_in_month": days_in_month,
        "student_name": f"{user.first_name or ''} {user.last_name or ''}".strip() or user.username or "Learner",
        "first_name": user.first_name or "Learner",
        "current_streak": int(getattr(user, "streak", 0) or 0),
        "streak_freezes": int(getattr(user, "streak_freezes", 0) or 0),
        "has_activity": has_activity,
        "total_actions": total_actions,
        "active_days": active_days_count,
        "total_focus_minutes": total_focus_minutes,
        "lessons_completed": lessons_completed,
        "prev_month_lessons": int(prev_month_lessons),
        "lessons_delta": lessons_completed - int(prev_month_lessons),
        "assessments_taken": assessments_taken,
        "avg_assessment_pct": avg_assessment_pct,
        "best_assessment_pct": best_assessment_pct,
        "duels_played": duels_played,
        "duels_won": duels_won,
        "study_sets_created": study_sets_created,
        "credits_earned": int(credits_earned),
        "badges_unlocked": badges_unlocked,
        "duo_partner_name": duo_partner_name,
        "best_duo_streak": best_duo_streak,
        "peak_weekday": peak_weekday,
        "peak_window": peak_window,
        "daily_counts": daily_counts,
        "weekly_rhythm": weekly_rhythm,
        "subject_breakdown": subject_breakdown,
        "courses_progress": courses_progress[:6],
        "top_course": top_course,
        "closest_cert_course": closest_cert,
        "reflection": reflection,
    }


# ─────────────────────────────────────────────────────────────────────────────
# 4. HIGH-DPI PILLOW CHART RENDERER (1120×560 PNG FOR EMAIL CLIENTS)
# ─────────────────────────────────────────────────────────────────────────────

def _load_font(size: int, bold: bool = False):
    candidates = (
        [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
            "C:\\Windows\\Fonts\\segoeuib.ttf",
            "C:\\Windows\\Fonts\\arialbd.ttf",
        ]
        if bold
        else [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
            "C:\\Windows\\Fonts\\segoeui.ttf",
            "C:\\Windows\\Fonts\\arial.ttf",
        ]
    )
    for path in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size=size)
            except Exception:
                continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def render_monthly_recap_chart_png(recap: Dict[str, Any]) -> bytes:
    """
    Renders a crisp 1120×560 Retina editorial PNG chart card combining:
    - Left: 30-day consistency calendar heatmap (Mon-Sun)
    - Right: Weekly momentum bar chart (W1..W5)
    """
    W, H = 1120, 560
    img = Image.new("RGB", (W, H), "#F6FAF6")
    draw = ImageDraw.Draw(img)

    # Outer frame
    draw.rounded_rectangle([14, 14, W - 14, H - 14], radius=24, fill="#FFFFFF", outline="#DCE6DC", width=2)

    f_eyebrow = _load_font(18, bold=True)
    f_title = _load_font(28, bold=True)
    f_pill = _load_font(17, bold=True)
    f_label = _load_font(16, bold=True)
    f_small = _load_font(15, bold=False)
    f_day = _load_font(15, bold=True)
    f_val = _load_font(18, bold=True)

    month_label = str(recap.get("month_label") or "Monthly Recap").upper()
    active_days = int(recap.get("active_days") or 0)
    lessons = int(recap.get("lessons_completed") or 0)
    mins = int(recap.get("total_focus_minutes") or 0)

    # Top header
    draw.text((48, 42), f"{month_label}  ·  LEARNING RHYTHM", font=f_eyebrow, fill="#146C2E")
    draw.text((48, 70), "Consistency & Weekly Pace", font=f_title, fill="#112012")

    # Top right summary pills
    pills = [
        (f"{active_days} Active Days", "#EDF7EE", "#035800"),
        (f"{lessons} Lessons", "#EDF7EE", "#035800"),
        (f"{mins} Focus Mins", "#F2F5F2", "#2C3E2E"),
    ]
    px = W - 48
    for text_val, bg, fg in reversed(pills):
        bbox = draw.textbbox((0, 0), text_val, font=f_pill)
        tw = bbox[2] - bbox[0]
        pw = tw + 28
        px -= pw
        draw.rounded_rectangle([px, 56, px + pw, 98], radius=20, fill=bg)
        draw.text((px + 14, 66), text_val, font=f_pill, fill=fg)
        px -= 10

    # Divider line
    draw.line([(48, 126), (W - 48, 126)], fill="#E4ECE4", width=2)

    # ── LEFT PANEL: 30-Day Consistency Calendar Heatmap ──
    draw.text((48, 146), "30-DAY CONSISTENCY HEATMAP", font=f_label, fill="#4F6351")
    dow_labels = ["M", "T", "W", "T", "F", "S", "S"]
    grid_x0 = 48
    grid_y0 = 180
    cell_size = 54
    gap = 10

    for idx, dl in enumerate(dow_labels):
        cx = grid_x0 + idx * (cell_size + gap) + cell_size // 2
        draw.text((cx, grid_y0), dl, font=f_small, fill="#6B7E6D", anchor="mm")

    daily_counts = recap.get("daily_counts") or []
    first_wd = int(recap.get("first_day_weekday") or 0)
    cal_y0 = grid_y0 + 22

    for item in daily_counts:
        d_num = int(item.get("day") or 1)
        acts = int(item.get("actions") or 0)
        slot = first_wd + (d_num - 1)
        col = slot % 7
        row = slot // 7
        if row > 5:
            continue
        x1 = grid_x0 + col * (cell_size + gap)
        y1 = cal_y0 + row * (cell_size + gap)
        x2 = x1 + cell_size
        y2 = y1 + cell_size

        if acts == 0:
            fill, fg = "#EDF2ED", "#7F9181"
        elif acts == 1:
            fill, fg = "#BBF7D0", "#14532D"
        elif acts <= 3:
            fill, fg = "#4ADE80", "#052E16"
        else:
            fill, fg = "#15803D", "#FFFFFF"

        draw.rounded_rectangle([x1, y1, x2, y2], radius=10, fill=fill)
        draw.text(((x1 + x2) // 2, (y1 + y2) // 2), str(d_num), font=f_day, fill=fg, anchor="mm")

    # Legend under heatmap
    leg_y = 505
    draw.text((grid_x0, leg_y), "Less", font=f_small, fill="#6B7E6D", anchor="lm")
    lx = grid_x0 + 48
    for sw_color in ("#EDF2ED", "#BBF7D0", "#4ADE80", "#15803D"):
        draw.rounded_rectangle([lx, leg_y - 9, lx + 18, leg_y + 9], radius=5, fill=sw_color)
        lx += 24
    draw.text((lx + 4, leg_y), "More", font=f_small, fill="#6B7E6D", anchor="lm")

    # Vertical divider between panels
    draw.line([(540, 150), (540, 512)], fill="#E8EFE8", width=2)

    # ── RIGHT PANEL: Weekly Momentum Bar Chart ──
    rx0 = 584
    rx1 = W - 48
    draw.text((rx0, 146), "WEEKLY MOMENTUM (ACTIONS)", font=f_label, fill="#4F6351")

    weekly = recap.get("weekly_rhythm") or [
        {"label": "W1", "actions": 0, "minutes": 0},
        {"label": "W2", "actions": 0, "minutes": 0},
        {"label": "W3", "actions": 0, "minutes": 0},
        {"label": "W4", "actions": 0, "minutes": 0},
    ]
    max_acts = max([int(w.get("actions") or 0) for w in weekly] + [4])
    chart_top = 212
    chart_bot = 434
    chart_h = chart_bot - chart_top

    # Horizontal baseline gridlines
    for step in range(4):
        gy = chart_bot - int((chart_h / 3) * step)
        draw.line([(rx0, gy), (rx1, gy)], fill="#ECF2EC" if step > 0 else "#CEDBCE", width=2)

    n_bars = len(weekly)
    total_cw = rx1 - rx0
    slot_w = total_cw / max(1, n_bars)
    bar_w = min(68, int(slot_w * 0.62))

    peak_w = max([int(w.get("actions") or 0) for w in weekly] + [0])
    for idx, w in enumerate(weekly):
        acts = int(w.get("actions") or 0)
        lbl = str(w.get("label") or f"W{idx+1}")
        cx = int(rx0 + slot_w * idx + slot_w / 2)
        bx1 = cx - bar_w // 2
        bx2 = cx + bar_w // 2
        bh = int((acts / max_acts) * (chart_h - 14)) if acts > 0 else 8
        by1 = chart_bot - bh
        is_peak = acts > 0 and acts == peak_w
        bar_color = "#035800" if is_peak else ("#22C55E" if acts > 0 else "#E2EBE2")
        draw.rounded_rectangle([bx1, by1, bx2, chart_bot], radius=10, fill=bar_color)
        draw.text((cx, by1 - 18), str(acts), font=f_val, fill="#035800" if is_peak else "#3D5140", anchor="mm")
        draw.text((cx, chart_bot + 22), lbl, font=f_label, fill="#4F6351", anchor="mm")

    # Peak rhythm caption pill
    peak_wd = recap.get("peak_weekday")
    peak_win = recap.get("peak_window")
    caption = (
        f"Peak study window: {_singular_day(peak_wd)} {peak_win}"
        if peak_wd and peak_win
        else "Keep showing up — every session builds momentum"
    )
    draw.rounded_rectangle([rx0, 480, rx1, 520], radius=12, fill="#F1F7F1", outline="#DCE7DC", width=1)
    draw.text(((rx0 + rx1) // 2, 500), caption, font=f_small, fill="#146C2E", anchor="mm")

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


# ─────────────────────────────────────────────────────────────────────────────
# 5. EMAIL HTML BUILDERS & BATCH DISPATCHER
# ─────────────────────────────────────────────────────────────────────────────

def build_monthly_recap_email_html(
    user: models.User,
    recap: Dict[str, Any],
    recap_url: str,
    chart_png_url: str,
    prefs_url: str,
) -> Tuple[str, str]:
    """Returns (subject, html) for either the full graphical recap or quiet fresh-start note."""
    first_name = _html.escape(str(recap.get("first_name") or user.first_name or "Learner"))
    month_label = _html.escape(str(recap.get("month_label") or "Last Month"))
    refl = recap.get("reflection") or {}
    headline = _html.escape(str(refl.get("headline") or f"Your {month_label} Recap"))
    body_text = _html.escape(str(refl.get("body") or ""))
    next_step = _html.escape(str(refl.get("next_step") or ""))
    safe_recap_url = _html.escape(recap_url, quote=True)
    safe_prefs_url = _html.escape(prefs_url, quote=True)

    # ── Quiet Learner: Short, Warm Fresh-Start Note (No empty zero-charts!) ──
    if not recap.get("has_activity"):
        subject = f"A fresh month on Nu Age, {user.first_name or 'there'}"
        top_c = recap.get("top_course")
        cta_url = top_c["resume_url"] if top_c and top_c.get("resume_url") else f"{PORTAL_URL}/courses"
        cta_label = (
            f"Resume {top_c['title']} →" if top_c and top_c.get("title") else "Explore a Quick Lesson →"
        )
        safe_cta_url = _html.escape(cta_url, quote=True)
        safe_cta_label = _html.escape(cta_label)
        html_out = f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="UTF-8" /><meta name="viewport" content="width=device-width,initial-scale=1.0" /></head>
<body style="margin:0;padding:0;background:#F4F7F4;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;color:#142315;">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="background:#F4F7F4;padding:28px 14px;">
    <tr><td align="center">
      <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="max-width:560px;background:#FFFFFF;border:1px solid #DFE7DF;border-radius:16px;overflow:hidden;">
        <tr><td style="height:5px;background:#035800;font-size:0;line-height:0;">&nbsp;</td></tr>
        <tr><td style="padding:28px 32px 12px 32px;">
          <span style="font-size:17px;font-weight:900;color:#035800;">Nu Age</span>
        </td></tr>
        <tr><td style="padding:4px 32px 24px 32px;">
          <h1 style="margin:0 0 12px 0;font-size:21px;font-weight:800;color:#112012;">{headline}</h1>
          <p style="margin:0 0 18px 0;font-size:14.5px;line-height:1.65;color:#334635;">{body_text}</p>
          <table role="presentation" cellpadding="0" cellspacing="0" border="0">
            <tr><td style="background:#035800;border-radius:10px;">
              <a href="{safe_cta_url}" style="display:inline-block;padding:12px 24px;font-size:14px;font-weight:700;color:#FFFFFF;text-decoration:none;">{safe_cta_label}</a>
            </td></tr>
          </table>
        </td></tr>
        <tr><td style="padding:16px 32px 20px 32px;background:#F8FAF8;border-top:1px solid #E4ECE4;font-size:11.5px;color:#627564;">
          Monthly summary from Nu Age &middot; <a href="{safe_prefs_url}" style="color:#146C2E;">Email preferences</a>
        </td></tr>
      </table>
    </td></tr>
  </table>
</body></html>"""
        return subject, html_out

    # ── Active Learner: Full Graphical Monthly Learning Recap ──
    subject = f"Your {recap['month_label']} Learning Recap on Nu Age"
    safe_chart_url = _html.escape(chart_png_url, quote=True)

    delta = int(recap.get("lessons_delta") or 0)
    delta_pill = (
        f'<span style="display:inline-block;margin-left:8px;padding:3px 9px;background:#E6F6E9;border-radius:99px;font-size:11px;font-weight:700;color:#035800;">+{delta} vs last month</span>'
        if delta > 0
        else ""
    )

    # Course Mastery Bars
    course_rows_html = ""
    for c in (recap.get("courses_progress") or [])[:4]:
        c_title = _html.escape(str(c.get("title") or "Course"))
        c_pct = max(0, min(100, int(c.get("progress_pct") or 0)))
        c_rem = int(c.get("remaining_lessons") or 0)
        c_meta = (
            "Completed!"
            if c_pct >= 100
            else (
                f"{c_rem} lesson{'s' if c_rem != 1 else ''} to certificate"
                if c.get("has_certificate") and c_rem > 0
                else f"{c.get('completed_lessons', 0)}/{c.get('total_lessons', 0)} lessons"
            )
        )
        course_rows_html += f"""
          <tr>
            <td style="padding:10px 0;">
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">
                <tr>
                  <td style="font-size:13px;font-weight:700;color:#142315;">{c_title}</td>
                  <td align="right" style="font-size:12px;font-weight:700;color:#146C2E;">{c_pct}%</td>
                </tr>
              </table>
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="margin-top:6px;background:#E4ECE4;border-radius:99px;height:7px;">
                <tr>
                  <td width="{max(4, c_pct)}%" style="background:#146C2E;border-radius:99px;height:7px;font-size:0;line-height:0;">&nbsp;</td>
                  <td width="{max(0, 100 - max(4, c_pct))}%" style="font-size:0;line-height:0;">&nbsp;</td>
                </tr>
              </table>
              <div style="margin-top:4px;font-size:11px;color:#627564;">{_html.escape(c_meta)}</div>
            </td>
          </tr>"""

    avg_str = (
        f"{round(recap['avg_assessment_pct'])}%" if recap.get("avg_assessment_pct") is not None else "—"
    )
    top_course = recap.get("closest_cert_course") or recap.get("top_course")
    secondary_cta_html = ""
    if top_course and top_course.get("resume_url"):
        s_url = _html.escape(top_course["resume_url"], quote=True)
        s_title = str(top_course.get("title") or "Course")
        s_short = (s_title[:24] + "...") if len(s_title) > 26 else s_title
        secondary_cta_html = f"""
          <td style="padding-left:10px;">
            <a href="{s_url}" style="display:inline-block;padding:12px 18px;font-size:13px;font-weight:700;color:#035800;border:1px solid #C8DAC8;border-radius:10px;text-decoration:none;">Continue {_html.escape(s_short)}</a>
          </td>"""

    html_out = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1.0" />
  <title>{subject}</title>
</head>
<body style="margin:0;padding:0;background:#F4F7F4;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;color:#142315;">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="background:#F4F7F4;padding:28px 12px;">
    <tr><td align="center">
      <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="max-width:600px;background:#FFFFFF;border:1px solid #DCE6DC;border-radius:18px;overflow:hidden;">
        <tr><td style="height:6px;background:#035800;font-size:0;line-height:0;">&nbsp;</td></tr>
        <tr>
          <td style="padding:26px 28px 8px 28px;">
            <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">
              <tr>
                <td><span style="font-size:18px;font-weight:900;color:#035800;">Nu Age</span></td>
                <td align="right"><span style="display:inline-block;padding:4px 11px;background:#EDF7EE;border-radius:99px;font-size:10.5px;font-weight:700;color:#146C2E;text-transform:uppercase;letter-spacing:0.6px;">{month_label} Recap</span></td>
              </tr>
            </table>
          </td>
        </tr>
        <tr>
          <td style="padding:10px 28px 18px 28px;">
            <h1 style="margin:0 0 8px 0;font-size:23px;line-height:1.25;font-weight:800;color:#112012;">{headline}{delta_pill}</h1>
            <p style="margin:0;font-size:14.5px;line-height:1.65;color:#334635;">{body_text}</p>
          </td>
        </tr>
        <tr>
          <td style="padding:0 24px 20px 24px;">
            <img src="{safe_chart_url}" width="552" alt="{month_label} Learning Rhythm Heatmap and Weekly Chart" style="width:100%;max-width:552px;height:auto;border-radius:14px;display:block;border:1px solid #E4ECE4;" />
          </td>
        </tr>
        <tr>
          <td style="padding:0 28px 20px 28px;">
            <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">
              <tr>
                <td width="32%" style="background:#F7FAF7;border:1px solid #E2ECE2;border-radius:12px;padding:12px 10px;text-align:center;">
                  <div style="font-size:20px;font-weight:900;color:#035800;">{recap['assessments_taken']}</div>
                  <div style="font-size:10.5px;font-weight:700;color:#5A6E5C;text-transform:uppercase;">Assessments ({avg_str})</div>
                </td>
                <td width="2%">&nbsp;</td>
                <td width="32%" style="background:#F7FAF7;border:1px solid #E2ECE2;border-radius:12px;padding:12px 10px;text-align:center;">
                  <div style="font-size:20px;font-weight:900;color:#035800;">{recap['duels_won']}/{recap['duels_played']}</div>
                  <div style="font-size:10.5px;font-weight:700;color:#5A6E5C;text-transform:uppercase;">Duels Won</div>
                </td>
                <td width="2%">&nbsp;</td>
                <td width="32%" style="background:#F7FAF7;border:1px solid #E2ECE2;border-radius:12px;padding:12px 10px;text-align:center;">
                  <div style="font-size:20px;font-weight:900;color:#035800;">+{recap['credits_earned']}</div>
                  <div style="font-size:10.5px;font-weight:700;color:#5A6E5C;text-transform:uppercase;">Nu Credits</div>
                </td>
              </tr>
            </table>
          </td>
        </tr>
        {f'<tr><td style="padding:0 28px 18px 28px;"><div style="font-size:11px;font-weight:800;color:#4F6351;text-transform:uppercase;letter-spacing:0.6px;margin-bottom:4px;">Course &amp; Certificate Progress</div><table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">{course_rows_html}</table></td></tr>' if course_rows_html else ''}
        <tr>
          <td style="padding:0 28px 22px 28px;">
            <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="background:#F3F8F3;border-left:4px solid #146C2E;border-radius:8px;">
              <tr>
                <td style="padding:14px 16px;">
                  <div style="font-size:10.5px;font-weight:800;text-transform:uppercase;color:#146C2E;letter-spacing:0.5px;margin-bottom:3px;">Next Move for This Month</div>
                  <div style="font-size:13.5px;line-height:1.5;color:#1C2E1E;">{next_step}</div>
                </td>
              </tr>
            </table>
          </td>
        </tr>
        <tr>
          <td style="padding:0 28px 28px 28px;">
            <table role="presentation" cellpadding="0" cellspacing="0" border="0">
              <tr>
                <td style="background:#035800;border-radius:10px;">
                  <a href="{safe_recap_url}" style="display:inline-block;padding:12px 22px;font-size:13.5px;font-weight:700;color:#FFFFFF;text-decoration:none;">Open Interactive Recap →</a>
                </td>
                {secondary_cta_html}
              </tr>
            </table>
          </td>
        </tr>
        <tr>
          <td style="padding:16px 28px 20px 28px;background:#F8FAF8;border-top:1px solid #E4ECE4;font-size:11.5px;color:#627564;">
            Sent on the 1st of each month from Nu Age &middot; <a href="{safe_prefs_url}" style="color:#146C2E;font-weight:600;">Email preferences</a>
          </td>
        </tr>
      </table>
    </td></tr>
  </table>
</body>
</html>"""
    return subject, html_out


def send_monthly_recap_email_for_user(
    db: Session,
    user: models.User,
    period: Optional[str] = None,
    notify_in_app: bool = True,
) -> Tuple[bool, Dict[str, Any]]:
    recap = compute_user_monthly_recap(db, user, period=period)
    recap_period = recap["period"]
    tok = create_retention_token(user.id, "monthly_recap", extra={"period": recap_period}, expires_days=90)
    q_tok = quote(tok, safe="")
    recap_url = f"{PORTAL_URL}/recap/{recap_period}?token={q_tok}"
    chart_png_url = f"{API_BASE_URL}/notifications/monthly-recap/{recap_period}/chart.png?token={q_tok}"
    prefs_url = build_email_prefs_url(user.id)

    subject, html_out = build_monthly_recap_email_html(
        user=user,
        recap=recap,
        recap_url=recap_url,
        chart_png_url=chart_png_url,
        prefs_url=prefs_url,
    )
    ok = send_email(to=user.email, subject=subject, html=html_out)
    sent = ok is not False
    if sent and notify_in_app and recap.get("has_activity"):
        try:
            dispatch_notification(
                db=db,
                recipient_user_ids=[user.id],
                title=f"Your {recap['month_label']} Learning Recap is ready!",
                body=f"You logged {recap['active_days']} active days and {recap['lessons_completed']} lessons. Tap to view your charts & share card.",
                category="monthly_recap",
                action_route=f"/recap/{recap_period}",
                data_payload={"type": "monthly_recap", "period": recap_period},
                send_push=True,
                collapse_id=f"monthly_recap_{recap_period}",
            )
        except Exception as n_err:
            print(f"[monthly_recap] Notify warning for {user.id}: {n_err}")
    return sent, recap


def dispatch_monthly_recaps_batch(
    db: Session,
    target_period: Optional[str] = None,
    batch_limit: int = 100,
) -> Dict[str, Any]:
    """
    Idempotent batch sender invoked by the autonomous worker on the 1st of each month (9:00 AM WAT).
    Skips users who already received `target_period`.
    For 0-activity users, only sends the fresh-start note if seen/created in the last 60 days.
    """
    resolved_period, _, _, _, _ = resolve_recap_period(target_period)
    today_wat = datetime.now(WAT_TZ).date()
    cutoff_60d_date = today_wat - timedelta(days=60)
    cutoff_60d_utc = datetime.now(timezone.utc) - timedelta(days=60)

    candidates = (
        db.query(models.User)
        .filter(
            models.User.is_verified == True,
            models.User.email.isnot(None),
            or_(
                models.User.last_monthly_recap_period.is_(None),
                models.User.last_monthly_recap_period != resolved_period,
            ),
        )
        .limit(batch_limit)
        .all()
    )

    stats = {"period": resolved_period, "evaluated": len(candidates), "active_sent": 0, "fresh_start_sent": 0, "skipped_cold": 0, "failed": 0}
    for u in candidates:
        try:
            recap = compute_user_monthly_recap(db, u, period=resolved_period)
            if not recap.get("has_activity"):
                last_login = getattr(u, "last_login_date", None)
                created_at = getattr(u, "created_at", None)
                if created_at and created_at.tzinfo is None:
                    created_at = created_at.replace(tzinfo=timezone.utc)
                is_recent = (last_login and last_login >= cutoff_60d_date) or (created_at and created_at >= cutoff_60d_utc)
                if not is_recent:
                    u.last_monthly_recap_period = resolved_period
                    db.commit()
                    stats["skipped_cold"] += 1
                    continue

            sent, _ = send_monthly_recap_email_for_user(db, u, period=resolved_period, notify_in_app=True)
            u.last_monthly_recap_period = resolved_period
            db.commit()
            if sent:
                if recap.get("has_activity"):
                    stats["active_sent"] += 1
                else:
                    stats["fresh_start_sent"] += 1
            else:
                stats["failed"] += 1
        except Exception as ex:
            db.rollback()
            stats["failed"] += 1
            print(f"[monthly_recap] Batch error for {getattr(u, 'id', None)}: {ex}")

    return stats
