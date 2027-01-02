"""
Centralized Daily Streak & Activity Reconciliation Service (WAT / Africa/Lagos).

Ensures solo study/login streaks and Duo accountability streaks:
1. Advance reliably once per calendar day (Africa/Lagos, UTC+1) across persistent
   authenticated sessions (GET /users/me, POST /users/auth/refresh, login, OAuth,
   lesson completions, and study sessions) — not only on password re-entry.
2. Heal seamlessly for users who were active yesterday via persistent tokens,
   lesson completions, or duo sessions before `last_login_date` tracking was unified.
3. Decay stale streaks (`last_login_date < yesterday_wat`) to 0 so leaderboards,
   profile cards, and Tier-9 Broken Streak Recovery stay accurate.
"""

from datetime import date, datetime, time, timedelta, timezone
from typing import Optional
import pytz
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

import models

WAT_TZ = pytz.timezone("Africa/Lagos")


def get_today_wat() -> date:
    """Returns the current calendar date in Nigeria Time (Africa/Lagos, UTC+1)."""
    return datetime.now(WAT_TZ).date()


def _wat_day_bounds_utc(target_date: date) -> tuple[datetime, datetime]:
    """Returns (start_utc, end_utc) for a given WAT calendar date."""
    local_start = WAT_TZ.localize(datetime.combine(target_date, time.min))
    local_end = local_start + timedelta(days=1)
    return local_start.astimezone(timezone.utc), local_end.astimezone(timezone.utc)


def _was_user_active_on_wat_date(db: Session, user_id, target_date: date) -> bool:
    """
    Checks whether a user recorded real platform activity on `target_date` (WAT)
    even if `user.last_login_date` was not updated (e.g. persistent refresh-token session).
    """
    start_utc, end_utc = _wat_day_bounds_utc(target_date)

    has_lp = (
        db.query(models.LessonProgress.id)
        .filter(
            models.LessonProgress.student_id == user_id,
            models.LessonProgress.completed_at >= start_utc,
            models.LessonProgress.completed_at < end_utc,
        )
        .first()
        is not None
    )
    if has_lp:
        return True

    has_rt = (
        db.query(models.RefreshToken.id)
        .filter(
            models.RefreshToken.user_id == user_id,
            models.RefreshToken.created_at >= start_utc,
            models.RefreshToken.created_at < end_utc,
        )
        .first()
        is not None
    )
    if has_rt:
        return True

    has_duo = (
        db.query(models.StudyPartnership.id)
        .filter(
            models.StudyPartnership.status == "active",
            or_(
                (models.StudyPartnership.user_a_id == user_id)
                & (models.StudyPartnership.user_a_last_study_date == target_date),
                (models.StudyPartnership.user_b_id == user_id)
                & (models.StudyPartnership.user_b_last_study_date == target_date),
            ),
        )
        .first()
        is not None
    )
    return has_duo


def get_max_active_duo_streak(db: Session, user_id, today_wat: Optional[date] = None) -> int:
    """Returns the highest non-expired Duo Streak across the user's active partnerships."""
    today = today_wat or get_today_wat()
    yesterday = today - timedelta(days=1)
    partnerships = (
        db.query(models.StudyPartnership)
        .filter(
            models.StudyPartnership.status == "active",
            or_(
                models.StudyPartnership.user_a_id == user_id,
                models.StudyPartnership.user_b_id == user_id,
            ),
        )
        .all()
    )
    best = 0
    for p in partnerships:
        val = p.duo_streak or 0
        if p.last_duo_streak_date and p.last_duo_streak_date < yesterday:
            val = 0
        if val > best:
            best = val
    return best


def sync_user_daily_streak(
    db: Session,
    user: Optional[models.User],
    commit: bool = True,
    today_override: Optional[date] = None,
) -> int:
    """
    Idempotently reconciles and advances `user.streak` and `user.last_login_date`
    for today's WAT date.

    - O(1) zero-query fast path if `user.last_login_date == today_wat` and `streak >= 1`.
    - Increments `streak` by 1 if active yesterday (`last_login_date == yesterday_wat`
      or verified platform activity occurred yesterday).
    - Resets `streak` to 1 if yesterday was missed or first-ever active day.
    - Advances the `login_streak` / `streak_5_day` objective without regressing higher duo streaks.
    """
    if user is None or getattr(user, "is_verified", True) is False:
        return getattr(user, "streak", 0) or 0

    today = today_override or get_today_wat()
    current_streak = getattr(user, "streak", 0) or 0

    # Fast path: already reconciled today — zero DB queries or commits
    if user.last_login_date == today and current_streak >= 1:
        return current_streak

    yesterday = today - timedelta(days=1)
    two_days_ago = today - timedelta(days=2)
    shield_consumed = False

    try:
        if user.last_login_date == today:
            new_streak = max(1, current_streak)
        elif user.last_login_date == yesterday:
            new_streak = max(1, current_streak) + 1
        elif _was_user_active_on_wat_date(db, user.id, yesterday):
            # Seamless healing for persistent sessions active yesterday
            base = current_streak if current_streak >= 1 else 1
            new_streak = base + 1
        else:
            # Check if the user missed only 1 day and has an equipped Streak Shield
            missed_only_one_day = current_streak >= 1 and (
                user.last_login_date == two_days_ago
                or _was_user_active_on_wat_date(db, user.id, two_days_ago)
            )
            available_shields = int(getattr(user, "streak_freezes", 0) or 0)
            last_freeze = getattr(user, "last_streak_freeze_date", None)
            if missed_only_one_day and available_shields > 0 and last_freeze != yesterday:
                user.streak_freezes = max(0, available_shields - 1)
                user.last_streak_freeze_date = yesterday
                new_streak = current_streak
                shield_consumed = True
            else:
                new_streak = 1

        user.streak = new_streak
        user.last_login_date = today

        if commit:
            db.commit()
        else:
            db.flush()

        if commit and shield_consumed:
            try:
                from services.notifications import dispatch_notification

                remaining_shields = int(getattr(user, "streak_freezes", 0) or 0)
                dispatch_notification(
                    db=db,
                    recipient_user_ids=[user.id],
                    title=f"🛡️ Streak Shield saved your {new_streak}-day flame!",
                    body=(
                        f"You missed yesterday, so 1 Streak Shield automatically stepped in to protect "
                        f"your {new_streak}-day streak. {remaining_shields} shield(s) remaining."
                    ),
                    category="streak_shield",
                    action_route="/store?tab=exchange",
                    send_push=True,
                    collapse_id=f"streak_shield_{yesterday.isoformat()}",
                )
            except Exception as notify_err:
                print(f"[StreakService] Shield notification notice for {user.id}: {notify_err}")

        # Sync streak objective using max(solo_streak, active_duo_streak) so neither clobbers the other
        try:
            from services import coin_service

            max_duo = get_max_active_duo_streak(db, user.id, today_wat=today)
            effective_obj_streak = max(new_streak, max_duo)
            if commit:
                coin_service.record_metric_event(
                    db, user.id, "login_streak", effective_obj_streak, set_absolute=True
                )
        except Exception as obj_err:
            print(f"[StreakService] Objective sync notice for {user.id}: {obj_err}")

        return new_streak
    except Exception as ex:
        if commit:
            try:
                db.rollback()
            except Exception:
                pass
        print(f"[StreakService] Failed to sync daily streak for {getattr(user, 'id', None)}: {ex}")
        return current_streak


def decay_expired_streaks(
    db: Session,
    commit: bool = True,
    today_override: Optional[date] = None,
) -> int:
    """
    Resets `user.streak = 0` for users whose `last_login_date < yesterday_wat`
    and who have no recorded activity yesterday or today.
    Keeps leaderboards, public profiles, and Broken Streak Recovery accurate.
    """
    today = today_override or get_today_wat()
    yesterday = today - timedelta(days=1)
    two_days_ago = today - timedelta(days=2)
    yesterday_start_utc, _ = _wat_day_bounds_utc(yesterday)

    try:
        recently_active_lp = (
            db.query(models.LessonProgress.student_id)
            .filter(models.LessonProgress.completed_at >= yesterday_start_utc)
        )
        recently_active_rt = (
            db.query(models.RefreshToken.user_id)
            .filter(models.RefreshToken.created_at >= yesterday_start_utc)
        )

        # Auto-apply equipped Streak Shields for learners who missed ONLY yesterday
        shield_candidates = (
            db.query(models.User)
            .filter(
                models.User.streak > 0,
                models.User.streak_freezes > 0,
                models.User.last_login_date == two_days_ago,
                or_(
                    models.User.last_streak_freeze_date.is_(None),
                    models.User.last_streak_freeze_date < yesterday,
                ),
                ~models.User.id.in_(recently_active_lp),
                ~models.User.id.in_(recently_active_rt),
            )
            .all()
        )
        shielded_notifications = []
        for u in shield_candidates:
            u.streak_freezes = max(0, int(u.streak_freezes or 0) - 1)
            u.last_streak_freeze_date = yesterday
            u.last_login_date = yesterday
            shielded_notifications.append((u.id, int(u.streak or 0), int(u.streak_freezes or 0)))

        if shielded_notifications:
            if commit:
                db.commit()
                try:
                    from services.notifications import dispatch_notification

                    for uid, streak_val, rem_val in shielded_notifications:
                        dispatch_notification(
                            db=db,
                            recipient_user_ids=[uid],
                            title=f"🛡️ Streak Shield saved your {streak_val}-day flame!",
                            body=(
                                f"You missed yesterday, so 1 Streak Shield automatically stepped in to protect "
                                f"your {streak_val}-day streak. {rem_val} shield(s) remaining."
                            ),
                            category="streak_shield",
                            action_route="/store?tab=exchange",
                            send_push=True,
                            collapse_id=f"streak_shield_{yesterday.isoformat()}",
                        )
                except Exception as notify_err:
                    print(f"[StreakService] Batch shield notify notice: {notify_err}")
            else:
                db.flush()

        decayed = (
            db.query(models.User)
            .filter(
                models.User.streak > 0,
                or_(
                    models.User.last_login_date.is_(None),
                    models.User.last_login_date < yesterday,
                ),
                ~models.User.id.in_(recently_active_lp),
                ~models.User.id.in_(recently_active_rt),
            )
            .update({"streak": 0}, synchronize_session=False)
        )
        if decayed and commit:
            db.commit()
        elif decayed:
            db.flush()
        return decayed or 0
    except Exception as ex:
        if commit:
            try:
                db.rollback()
            except Exception:
                pass
        print(f"[StreakService] Notice decaying expired streaks: {ex}")
        return 0
