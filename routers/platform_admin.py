import os
import sys
import io
import csv
import time
import asyncio
from uuid import UUID
from datetime import datetime, timezone, timedelta
from typing import List, Optional, Dict, Any, Tuple
import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter

from fastapi import APIRouter, Depends, HTTPException, status, Query, BackgroundTasks
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, EmailStr
from sqlalchemy import or_, and_, func, desc, String, cast
from sqlalchemy.orm import Session

from database import get_db, Settings
import models
from schemas import Roles
from services import auth, utils
from services.notifications import send_push_notification
from services.university_normalizer import normalize_university_name
import resend


router = APIRouter(prefix="/platform-admin", tags=["Platform Super Admin"])


# ─────────────────────────────────────────────────────────────────────────────
# PYDANTIC SCHEMAS
# ─────────────────────────────────────────────────────────────────────────────

class AdminLoginRequest(BaseModel):
    username: str  # Can be username or email
    password: str


class AdminVerifyResponse(BaseModel):
    access_token: str
    token_type: str = "Bearer"
    user_id: UUID
    username: str
    email: str
    role: str
    name: str


class PlatformAnalyticsResponse(BaseModel):
    total_users: int
    total_students: int
    total_teachers: int
    total_admins: int
    verified_users: int
    unverified_users: int
    active_today: int
    active_this_week: int
    total_organisations: int
    total_courses: int
    total_enrollments: int
    total_device_tokens: int


class AdminUserItem(BaseModel):
    id: UUID
    name: str
    first_name: str
    last_name: str
    username: str
    email: str
    number: Optional[str] = None
    role: str
    gender: str
    university: Optional[str] = None
    streak: int = 0
    is_verified: bool = False
    last_login_date: Optional[str] = None
    created_at: Optional[str] = None
    enrolled_courses_count: int = 0
    created_courses_count: int = 0
    organisations_count: int = 0


class AdminUsersPageResponse(BaseModel):
    items: List[AdminUserItem]
    total: int
    page: int
    limit: int
    total_pages: int


class AdminUserUpdateRequest(BaseModel):
    role: Optional[str] = None
    is_verified: Optional[bool] = None
    streak: Optional[int] = None
    university: Optional[str] = None


class BulkEmailRequest(BaseModel):
    audience: str = "all"  # "all", "students", "teachers", "admins", "unverified"
    subject: str
    body_html: str
    sender_name: Optional[str] = "Tobi from Nu Age"


class BulkPushRequest(BaseModel):
    audience: str = "all"  # "all", "students", "teachers", "admins", "unverified", "test_me"
    title: str
    body: str
    subtitle: Optional[str] = None
    image_url: Optional[str] = None
    action_route: Optional[str] = None
    action_button_label: Optional[str] = None
    priority: int = 10  # 10=high, 5=normal
    ttl_seconds: int = 86400  # 24h default
    test_user_id: Optional[str] = None
    test_email: Optional[str] = None


class BroadcastHistoryItem(BaseModel):
    id: int
    sender_username: Optional[str] = None
    title: str
    body: str
    subtitle: Optional[str] = None
    image_url: Optional[str] = None
    action_route: Optional[str] = None
    action_button_label: Optional[str] = None
    audience: str
    targeted_devices_count: int = 0
    delivered_count: int = 0
    failed_count: int = 0
    priority: int = 10
    ttl_seconds: int = 86400
    status: str
    created_at: Optional[str] = None


class BroadcastHistoryResponse(BaseModel):
    items: List[BroadcastHistoryItem]
    total: int
    page: int
    limit: int



# ─────────────────────────────────────────────────────────────────────────────
# SUPER ADMIN DEPENDENCY GUARD
# ─────────────────────────────────────────────────────────────────────────────

def get_configured_platform_admins() -> List[str]:
    """
    Retrieves the list of designated super admin usernames and emails
    using the codebase Settings() env search pattern in database.py
    with os.getenv fallback.
    """
    try:
        raw = getattr(Settings(), "PLATFORM_SUPER_ADMINS", "")
    except Exception:
        raw = ""
    if not raw:
        raw = os.getenv("PLATFORM_SUPER_ADMINS", "")
    admins = [s.strip().lower() for s in str(raw).split(",") if s.strip()]
    if "nu-admin" not in admins:
        admins.append("nu-admin")
    return admins


def get_current_super_admin(
    current_user: models.User = Depends(auth.get_current_user),
    db: Session = Depends(get_db),
) -> models.User:
    """
    Enforces that the caller is authenticated and possesses Platform Super Admin
    privileges (either role == Admin, or listed in PLATFORM_SUPER_ADMINS).
    """
    role_str = str(getattr(current_user, "role", "")).upper()
    is_admin_role = (getattr(current_user, "role", None) == Roles.ADMIN or "ADMIN" in role_str)

    configured_admins = get_configured_platform_admins()
    is_designated = (
        current_user.username.lower() in configured_admins
        or (current_user.email and current_user.email.lower() in configured_admins)
    )

    if not (is_admin_role or is_designated):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access forbidden: Platform Super Administrator privileges required.",
        )

    return current_user


# ─────────────────────────────────────────────────────────────────────────────
# 1. AUTHENTICATION & LOCK-SCREEN VERIFICATION
# ─────────────────────────────────────────────────────────────────────────────

@router.post("/auth/verify", response_model=AdminVerifyResponse)
def verify_super_admin_credentials(
    payload: AdminLoginRequest,
    db: Session = Depends(get_db),
):
    """
    Verifies super-admin credentials directly from the admin lock screen.
    Returns an elevated access token and admin profile.
    """
    ident = payload.username.strip()
    user = (
        db.query(models.User).filter(models.User.email == ident).first()
        or db.query(models.User).filter(models.User.username == ident).first()
    )

    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User account not found.")

    if not utils.verify_password(payload.password, user.password):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Incorrect password.")

    role_str = str(getattr(user, "role", "")).upper()
    is_admin_role = (getattr(user, "role", None) == Roles.ADMIN or "ADMIN" in role_str)
    configured_admins = get_configured_platform_admins()
    is_designated = (
        user.username.lower() in configured_admins
        or (user.email and user.email.lower() in configured_admins)
    )

    if not (is_admin_role or is_designated):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This account is not designated as a Nu-Age Platform Administrator.",
        )

    # Issue access token with is_super_admin payload
    token = auth.create_access_token({"email": user.email, "is_super_admin": True})

    full_name = f"{user.first_name} {user.last_name}".strip()
    return {
        "access_token": token["access_token"],
        "token_type": "Bearer",
        "user_id": user.id,
        "username": user.username,
        "email": user.email,
        "role": str(user.role.value if hasattr(user.role, "value") else user.role),
        "name": full_name or user.username,
    }


# ─────────────────────────────────────────────────────────────────────────────
# 2. PLATFORM ANALYTICS & TELEMETRY
# ─────────────────────────────────────────────────────────────────────────────

@router.get("/analytics", response_model=PlatformAnalyticsResponse)
def get_platform_analytics(
    current_admin: models.User = Depends(get_current_super_admin),
    db: Session = Depends(get_db),
):
    """
    Computes global platform KPIs: total users, roles breakdown, verification status,
    active users, total organisations, courses, and enrollments.
    """
    now = datetime.now(timezone.utc)
    today = now.date()
    seven_days_ago = today - timedelta(days=7)

    total_users = db.query(func.count(models.User.id)).scalar() or 0
    total_students = db.query(func.count(models.User.id)).filter(models.User.role == Roles.STUDENT).scalar() or 0
    total_teachers = db.query(func.count(models.User.id)).filter(models.User.role == Roles.TEACHER).scalar() or 0
    total_admins = db.query(func.count(models.User.id)).filter(models.User.role == Roles.ADMIN).scalar() or 0

    verified_users = db.query(func.count(models.User.id)).filter(models.User.is_verified == True).scalar() or 0
    unverified_users = total_users - verified_users

    active_today = db.query(func.count(models.User.id)).filter(models.User.last_login_date == today).scalar() or 0
    active_this_week = db.query(func.count(models.User.id)).filter(models.User.last_login_date >= seven_days_ago).scalar() or 0

    total_orgs = db.query(func.count(models.Organisation.id)).scalar() or 0
    total_courses = db.query(func.count(models.Course.id)).scalar() or 0

    # Total enrollments
    enrollment_table = models.Base.metadata.tables.get("enrollments")
    total_enrollments = 0
    if enrollment_table is not None:
        total_enrollments = db.query(func.count()).select_from(enrollment_table).scalar() or 0

    total_device_tokens = db.query(func.count(models.DeviceToken.id)).scalar() or 0

    return {
        "total_users": total_users,
        "total_students": total_students,
        "total_teachers": total_teachers,
        "total_admins": total_admins,
        "verified_users": verified_users,
        "unverified_users": unverified_users,
        "active_today": active_today,
        "active_this_week": active_this_week,
        "total_organisations": total_orgs,
        "total_courses": total_courses,
        "total_enrollments": total_enrollments,
        "total_device_tokens": total_device_tokens,
    }


# ─────────────────────────────────────────────────────────────────────────────
# 3. USER DIRECTORY & MANAGEMENT
# ─────────────────────────────────────────────────────────────────────────────

@router.get("/users", response_model=AdminUsersPageResponse)
def list_platform_users(
    q: Optional[str] = Query(None, description="Search query across name, username, email, university"),
    role: Optional[str] = Query(None, description="Filter by role: Student, Teacher, Admin"),
    is_verified: Optional[bool] = Query(None, description="Filter by verification state"),
    page: int = Query(1, ge=1),
    limit: int = Query(25, ge=1, le=100),
    sort_by: str = Query("created_desc", description="created_desc, created_asc, streak_desc, name_asc"),
    current_admin: models.User = Depends(get_current_super_admin),
    db: Session = Depends(get_db),
):
    """
    Returns a paginated list of users with search and filter controls.
    """
    query = db.query(models.User)

    if isinstance(q, str) and q.strip():
        term = f"%{q.strip().lower()}%"
        query = query.filter(
            or_(
                func.lower(models.User.first_name).like(term),
                func.lower(models.User.last_name).like(term),
                func.lower(func.concat(func.coalesce(models.User.first_name, ''), ' ', func.coalesce(models.User.last_name, ''))).like(term),
                func.lower(models.User.username).like(term),
                func.lower(models.User.email).like(term),
                func.lower(models.User.university).like(term),
            )
        )

    if isinstance(role, str) and role.strip() and role.lower() != "all":
        r_clean = role.strip().lower()
        matched_enum = None
        for r_enum in Roles:
            if r_enum.value.lower() == r_clean or r_enum.name.lower() == r_clean:
                matched_enum = r_enum
                break
        if matched_enum:
            query = query.filter(
                or_(
                    models.User.role == matched_enum,
                    models.User.role == matched_enum.value,
                    func.lower(func.cast(models.User.role, String)) == r_clean,
                )
            )
        else:
            query = query.filter(func.lower(func.cast(models.User.role, String)) == r_clean)

    if is_verified is not None:
        if is_verified is True:
            query = query.filter(models.User.is_verified == True)
        else:
            query = query.filter(or_(models.User.is_verified == False, models.User.is_verified.is_(None)))

    if sort_by == "created_asc":
        query = query.order_by(models.User.created_at.asc())
    elif sort_by == "streak_desc":
        query = query.order_by(models.User.streak.desc())
    elif sort_by == "name_asc":
        query = query.order_by(models.User.first_name.asc(), models.User.last_name.asc())
    else:
        query = query.order_by(models.User.created_at.desc())

    total = query.count()
    total_pages = max(1, (total + limit - 1) // limit)
    offset = (page - 1) * limit
    users = query.offset(offset).limit(limit).all()

    items = []
    for u in users:
        role_val = str(u.role.value if hasattr(u.role, "value") else u.role)
        gender_val = str(u.gender.value if hasattr(u.gender, "value") else u.gender)
        full_name = f"{u.first_name} {u.last_name}".strip()

        items.append(
            AdminUserItem(
                id=u.id,
                name=full_name or u.username,
                first_name=u.first_name,
                last_name=u.last_name,
                username=u.username,
                email=u.email,
                number=u.number,
                role=role_val,
                gender=gender_val,
                university=u.university,
                streak=u.streak or 0,
                is_verified=bool(u.is_verified),
                last_login_date=u.last_login_date.strftime("%Y-%m-%d") if u.last_login_date else None,
                created_at=u.created_at.strftime("%Y-%m-%d %H:%M") if u.created_at else None,
                enrolled_courses_count=len(u.courses) if hasattr(u, "courses") and u.courses else 0,
                created_courses_count=len(u.created_courses) if hasattr(u, "created_courses") and u.created_courses else 0,
                organisations_count=len(u.organisations) if hasattr(u, "organisations") and u.organisations else 0,
            )
        )

    return {
        "items": items,
        "total": total,
        "page": page,
        "limit": limit,
        "total_pages": total_pages,
    }


# ─────────────────────────────────────────────────────────────────────────────
# 3B. EXCEL (.XLSX) & CSV DATA EXPORT (Declared before {user_id} to prevent 422)
# ─────────────────────────────────────────────────────────────────────────────

def _generate_excel_workbook(users: List[models.User]) -> io.BytesIO:
    """
    Generates a beautifully styled Excel workbook containing all user information.
    """
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Nu-Age Users"

    # Brand Colors
    header_fill = PatternFill(start_color="1E293B", end_color="1E293B", fill_type="solid")  # Slate 800
    header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    data_font = Font(name="Calibri", size=10, color="0F172A")
    border_side = Side(border_style="thin", color="CBD5E1")
    cell_border = Border(left=border_side, right=border_side, top=border_side, bottom=border_side)

    headers = [
        "User ID",
        "Full Name",
        "First Name",
        "Last Name",
        "Username",
        "Email",
        "Phone Number",
        "Role",
        "Gender",
        "Verified",
        "Streak (Days)",
        "University",
        "Last Login Date",
        "Created At (UTC)",
    ]
    ws.append(headers)

    # Style Header Row
    for col_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center")
        cell.border = cell_border
    ws.row_dimensions[1].height = 28

    # Populate Data
    row_idx = 2
    for u in users:
        role_str = str(u.role.value if hasattr(u.role, "value") else u.role)
        gender_str = str(u.gender.value if hasattr(u.gender, "value") else u.gender)
        full_name = f"{u.first_name} {u.last_name}".strip()

        row_data = [
            str(u.id),
            full_name or u.username,
            u.first_name,
            u.last_name,
            u.username,
            u.email,
            u.number or "",
            role_str,
            gender_str,
            "Yes" if u.is_verified else "No",
            u.streak or 0,
            u.university or "",
            u.last_login_date.strftime("%Y-%m-%d") if u.last_login_date else "",
            u.created_at.strftime("%Y-%m-%d %H:%M:%S") if u.created_at else "",
        ]
        ws.append(row_data)

        # Style data cells
        for col_idx in range(1, len(row_data) + 1):
            c = ws.cell(row=row_idx, column=col_idx)
            c.font = data_font
            c.border = cell_border
            if col_idx in (1, 8, 9, 10, 11, 13, 14):
                c.alignment = Alignment(horizontal="center", vertical="center")
            else:
                c.alignment = Alignment(horizontal="left", vertical="center")

        ws.row_dimensions[row_idx].height = 20
        row_idx += 1

    # Auto-adjust column widths
    for col in ws.columns:
        max_len = 0
        col_letter = get_column_letter(col[0].column)
        for cell in col:
            val_str = str(cell.value or "")
            if len(val_str) > max_len:
                max_len = len(val_str)
        ws.column_dimensions[col_letter].width = max(max_len + 4, 12)

    output = io.BytesIO()
    wb.save(output)
    output.seek(0)
    return output


@router.get("/users/export")
def export_platform_users(
    format: str = "xlsx",
    role: Optional[str] = None,
    current_admin: models.User = Depends(get_current_super_admin),
    db: Session = Depends(get_db),
):
    """
    Exports all current platform users to a formatted Excel workbook (.xlsx) or CSV file.
    """
    query = db.query(models.User).order_by(models.User.created_at.desc())
    if isinstance(role, str) and role.strip() and role.lower() != "all":
        r_clean = role.strip().lower()
        matched_enum = None
        for r_enum in Roles:
            if r_enum.value.lower() == r_clean or r_enum.name.lower() == r_clean:
                matched_enum = r_enum
                break
        if matched_enum:
            query = query.filter(
                or_(
                    models.User.role == matched_enum,
                    models.User.role == matched_enum.value,
                    func.lower(func.cast(models.User.role, String)) == r_clean,
                )
            )
        else:
            query = query.filter(func.lower(func.cast(models.User.role, String)) == r_clean)

    users = query.all()
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    fmt = (format or "xlsx").strip().lower()

    if fmt == "csv":
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow([
            "User ID", "Full Name", "First Name", "Last Name", "Username", "Email",
            "Phone Number", "Role", "Gender", "Verified", "Streak", "University",
            "Last Login Date", "Created At"
        ])
        for u in users:
            role_str = str(u.role.value if hasattr(u.role, "value") else u.role)
            gender_str = str(u.gender.value if hasattr(u.gender, "value") else u.gender)
            writer.writerow([
                str(u.id), f"{u.first_name} {u.last_name}".strip(), u.first_name, u.last_name,
                u.username, u.email, u.number or "", role_str, gender_str,
                "Yes" if u.is_verified else "No", u.streak or 0, u.university or "",
                u.last_login_date.strftime("%Y-%m-%d") if u.last_login_date else "",
                u.created_at.strftime("%Y-%m-%d %H:%M:%S") if u.created_at else "",
            ])
        output.seek(0)
        return StreamingResponse(
            io.BytesIO(output.getvalue().encode("utf-8")),
            media_type="text/csv",
            headers={"Content-Disposition": f"attachment; filename=nu_age_users_{timestamp}.csv"},
        )

    # Default: Excel (.xlsx)
    excel_stream = _generate_excel_workbook(users)
    return StreamingResponse(
        excel_stream,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename=nu_age_users_{timestamp}.xlsx"},
    )


@router.get("/users/{user_id}", response_model=AdminUserItem)
def get_user_details(
    user_id: UUID,
    current_admin: models.User = Depends(get_current_super_admin),
    db: Session = Depends(get_db),
):
    """
    Returns complete details of a single user by ID.
    """
    u = db.query(models.User).filter(models.User.id == user_id).first()
    if not u:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found.")

    role_val = str(u.role.value if hasattr(u.role, "value") else u.role)
    gender_val = str(u.gender.value if hasattr(u.gender, "value") else u.gender)
    full_name = f"{u.first_name} {u.last_name}".strip()

    return AdminUserItem(
        id=u.id,
        name=full_name or u.username,
        first_name=u.first_name,
        last_name=u.last_name,
        username=u.username,
        email=u.email,
        number=u.number,
        role=role_val,
        gender=gender_val,
        university=u.university,
        streak=u.streak or 0,
        is_verified=bool(u.is_verified),
        last_login_date=u.last_login_date.strftime("%Y-%m-%d") if u.last_login_date else None,
        created_at=u.created_at.strftime("%Y-%m-%d %H:%M") if u.created_at else None,
        enrolled_courses_count=len(u.courses) if hasattr(u, "courses") and u.courses else 0,
        created_courses_count=len(u.created_courses) if hasattr(u, "created_courses") and u.created_courses else 0,
        organisations_count=len(u.organisations) if hasattr(u, "organisations") and u.organisations else 0,
    )


@router.patch("/users/{user_id}")
def update_user_attributes(
    user_id: UUID,
    payload: AdminUserUpdateRequest,
    current_admin: models.User = Depends(get_current_super_admin),
    db: Session = Depends(get_db),
):
    """
    Modifies a user's role, verification status, streak, or university.
    """
    u = db.query(models.User).filter(models.User.id == user_id).first()
    if not u:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found.")

    if payload.role is not None:
        r_clean = payload.role.strip().capitalize()
        for r_enum in Roles:
            if r_enum.value.lower() == r_clean.lower():
                u.role = r_enum
                break

    if payload.is_verified is not None:
        u.is_verified = payload.is_verified

    if payload.streak is not None:
        u.streak = max(0, payload.streak)

    if payload.university is not None:
        u.university = normalize_university_name(payload.university)

    db.commit()
    db.refresh(u)
    return {"message": "User updated successfully.", "user_id": str(u.id)}


@router.delete("/users/{user_id}")
def delete_user_account(
    user_id: UUID,
    current_admin: models.User = Depends(get_current_super_admin),
    db: Session = Depends(get_db),
):
    """
    Permanently deletes a user account with cascading cleanup of foreign-key dependencies
    (refresh tokens, device tokens, memberships, submissions, connections).
    """
    if str(current_admin.id) == str(user_id):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot delete your own super administrator account while logged in.",
        )

    u = db.query(models.User).filter(models.User.id == user_id).first()
    if not u:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found.")

    try:
        # 1. Clean up refresh tokens (foreign key with no default cascade)
        db.query(models.RefreshToken).filter(models.RefreshToken.user_id == user_id).delete()

        # 2. Clean up device tokens
        db.query(models.DeviceToken).filter(models.DeviceToken.user_id == user_id).delete()

        # 3. Clean up OTP records if present
        if u.email:
            db.query(models.SignupOTP).filter(models.SignupOTP.email == u.email).delete()
            db.query(models.PasswordResetOTP).filter(models.PasswordResetOTP.email == u.email).delete()

        # 4. Clean up monetization / credit tables explicitly
        try:
            from monetization_models import CreditBalance, CreditLedgerEntry, CreditPurchase
            db.query(CreditLedgerEntry).filter(CreditLedgerEntry.user_id == user_id).delete()
            db.query(CreditPurchase).filter(CreditPurchase.user_id == user_id).delete()
            db.query(CreditBalance).filter(CreditBalance.user_id == user_id).delete()
        except Exception as _mon_ex:
            print(f"[platform_admin] Monetization tables cleanup note: {_mon_ex}")

        # 5. Clean up user subscriptions
        db.query(models.UserSubscription).filter(models.UserSubscription.user_id == user_id).delete()

        # 5.5. Clean up courses where this user is the admin (Postgres ondelete="CASCADE" handles child tables)
        db.query(models.Course).filter(models.Course.admin_id == user_id).delete(synchronize_session=False)

        # 6. Delete the user (SQLAlchemy / Postgres cascades handle remaining child relations)
        db.delete(u)
        db.commit()
        return {"message": f"User account '{u.username}' ({u.email}) permanently deleted.", "user_id": str(user_id)}
    except Exception as ex:
        db.rollback()
        print(f"[platform_admin] Error deleting user {user_id}: {ex}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to delete user account: {ex}",
        )





# ─────────────────────────────────────────────────────────────────────────────
# 5. BULK COMMUNICATIONS (EMAIL & PUSH NOTIFICATIONS)
# ─────────────────────────────────────────────────────────────────────────────

def _filter_users_by_audience(db: Session, audience: str) -> List[models.User]:
    aud = (audience or "all").lower().strip()
    query = db.query(models.User)
    if aud == "students":
        query = query.filter(models.User.role == Roles.STUDENT)
    elif aud == "teachers":
        query = query.filter(models.User.role == Roles.TEACHER)
    elif aud == "admins":
        query = query.filter(models.User.role == Roles.ADMIN)
    elif aud == "unverified":
        query = query.filter(models.User.is_verified == False)
    return query.all()


def _dispatch_bulk_email_task(emails: List[str], subject: str, html_body: str, sender_name: str):
    """
    Background batch dispatcher for bulk emails using Resend with rate limit pacing.
    """
    resend.api_key = Settings().RESEND_API_KEY
    sender_email = f"{sender_name} <support@nu-age.name.ng>"

    batch_size = 50
    for i in range(0, len(emails), batch_size):
        chunk = emails[i : i + batch_size]
        for email in chunk:
            try:
                params: resend.Emails.SendParams = {
                    "from": sender_email,
                    "to": [email],
                    "subject": subject,
                    "html": html_body,
                }
                resend.Emails.send(params)
            except Exception as e:
                print(f"[platform_admin] Failed email to {email}: {e}")
        # Pace batches to respect provider rate limits
        time.sleep(0.5)


@router.post("/broadcast/email")
def broadcast_bulk_email(
    payload: BulkEmailRequest,
    background_tasks: BackgroundTasks,
    current_admin: models.User = Depends(get_current_super_admin),
    db: Session = Depends(get_db),
):
    """
    Sends a bulk email to all users matching the audience filter via Resend in the background.
    """
    if not payload.subject.strip():
        raise HTTPException(status_code=400, detail="Subject cannot be empty.")
    if not payload.body_html.strip():
        raise HTTPException(status_code=400, detail="Email body cannot be empty.")

    target_users = _filter_users_by_audience(db, payload.audience)
    emails = [u.email for u in target_users if u.email and "@" in u.email]

    if not emails:
        return {"message": "No users found matching audience criteria.", "recipient_count": 0}

    background_tasks.add_task(
        _dispatch_bulk_email_task,
        emails,
        payload.subject.strip(),
        payload.body_html.strip(),
        payload.sender_name or "Tobi from Nu Age",
    )

    return {
        "message": f"Bulk email queued successfully for {len(emails)} recipients in audience '{payload.audience}'.",
        "recipient_count": len(emails),
        "audience": payload.audience,
    }


@router.post("/broadcast/push")
def broadcast_bulk_push_notification(
    payload: BulkPushRequest,
    current_admin: models.User = Depends(get_current_super_admin),
    db: Session = Depends(get_db),
):
    """
    Dispatches a rich push notification via OneSignal & Firebase FCM to targeted devices,
    recording an audit entry in the notification_broadcasts database table.
    """
    if not payload.title.strip() or not payload.body.strip():
        raise HTTPException(status_code=400, detail="Notification title and body are required.")

    # ── 1. Resolve Target Audience ───────────────────────────────────────────
    is_test_to_me = payload.audience == "test_me"
    if is_test_to_me:
        target_users = [current_admin]
        user_ids = [current_admin.id]
    elif payload.audience == "all":
        target_users = []
        user_ids = []
    else:
        target_users = _filter_users_by_audience(db, payload.audience)
        user_ids = [u.id for u in target_users]

    if not user_ids and not is_test_to_me and payload.audience != "all":
        return {"message": "No users found matching audience criteria.", "device_count": 0}

    # ── 1.5 In-App UserNotification Persistence (PostgreSQL) ──────────────────
    target_route_path = (payload.action_route or "/notifications").strip()
    if not target_route_path.startswith("/"):
        target_route_path = "/" + target_route_path

    try:
        from services.notifications import dispatch_notification
        if is_test_to_me:
            dispatch_notification(
                db=db,
                recipient_user_ids=[current_admin.id],
                title=payload.title.strip(),
                body=payload.body.strip(),
                category="announcement",
                action_route=target_route_path,
                sender_id=current_admin.id,
                data_payload={"route": target_route_path, "image_url": payload.image_url},
                send_push=False,
                allow_self_notify=True,
            )
        elif payload.audience == "all":
            all_u_rows = db.query(models.User.id).all()
            all_uids = [r[0] for r in all_u_rows if r[0]]
            for c_idx in range(0, len(all_uids), 500):
                dispatch_notification(
                    db=db,
                    recipient_user_ids=all_uids[c_idx : c_idx + 500],
                    title=payload.title.strip(),
                    body=payload.body.strip(),
                    category="announcement",
                    action_route=target_route_path,
                    sender_id=current_admin.id,
                    data_payload={"route": target_route_path, "image_url": payload.image_url},
                    send_push=False,
                    allow_self_notify=True,
                )
        elif user_ids:
            dispatch_notification(
                db=db,
                recipient_user_ids=user_ids,
                title=payload.title.strip(),
                body=payload.body.strip(),
                category="announcement",
                action_route=target_route_path,
                sender_id=current_admin.id,
                data_payload={"route": target_route_path, "image_url": payload.image_url},
                send_push=False,
                allow_self_notify=True,
            )
    except Exception as in_app_ex:
        print(f"[platform_admin] Warning creating in-app UserNotification records: {in_app_ex}")

    # ── 2. OneSignal Rich Push Dispatch ──────────────────────────────────────
    onesignal_sent = False
    onesignal_id = None
    onesignal_recipients = 0
    try:
        settings = Settings()
        app_id = settings.get_onesignal_app_id()
        api_key = settings.get_onesignal_rest_api_key()

        if not app_id or not api_key:
            print(f"[platform_admin] WARNING: OneSignal broadcast skipped. Missing credentials. "
                  f"ONESIGNAL_APP_ID={'configured (' + settings.mask_onesignal_app_id() + ')' if app_id else 'MISSING'}, "
                  f"ONESIGNAL_REST_API_KEY={'configured (' + settings.mask_onesignal_key() + ')' if api_key else 'MISSING'}")
        else:
            import httpx
            onesignal_url = "https://api.onesignal.com/notifications"
            headers = {
                "Authorization": f"Key {api_key}",
                "Content-Type": "application/json; charset=utf-8",
            }
            target_route_path = (payload.action_route or "/notifications").strip()
            if not target_route_path.startswith("/"):
                target_route_path = "/" + target_route_path

            onesignal_payload = {
                "app_id": app_id,
                "headings": {"en": payload.title.strip()},
                "contents": {"en": payload.body.strip()},
                "data": {"route": target_route_path},
                "priority": payload.priority,
                "ttl": payload.ttl_seconds,
            }

            if payload.subtitle and payload.subtitle.strip():
                onesignal_payload["subtitle"] = {"en": payload.subtitle.strip()}

            if payload.image_url and payload.image_url.strip():
                img = payload.image_url.strip()
                onesignal_payload["big_picture"] = img
                onesignal_payload["ios_attachments"] = {"banner": img}

            if payload.action_button_label and payload.action_button_label.strip():
                onesignal_payload["buttons"] = [
                    {"id": "btn_action", "text": payload.action_button_label.strip()}
                ]

            targeted_uids_str = []
            test_target_name = current_admin.username
            if is_test_to_me:
                test_uid = current_admin.id
                if payload.test_email and payload.test_email.strip():
                    found_u = db.query(models.User).filter(models.User.email.ilike(payload.test_email.strip())).first()
                    if found_u:
                        test_uid = found_u.id
                        test_target_name = found_u.username or found_u.email
                elif payload.test_user_id and payload.test_user_id.strip():
                    try:
                        found_u = db.query(models.User).filter(models.User.id == UUID(payload.test_user_id.strip())).first()
                        if found_u:
                            test_uid = found_u.id
                            test_target_name = found_u.username or str(found_u.id)
                    except Exception:
                        pass
                targeted_uids_str = [str(test_uid)]
                onesignal_payload["include_aliases"] = {"external_id": targeted_uids_str}
                onesignal_payload["target_channel"] = "push"
            elif payload.audience == "all":
                onesignal_payload["included_segments"] = ["Subscribed Users"]
            else:
                targeted_uids_str = [str(uid) for uid in user_ids]
                onesignal_payload["include_aliases"] = {"external_id": targeted_uids_str}
                onesignal_payload["target_channel"] = "push"

            target_desc = f"segment 'Subscribed Users'" if payload.audience == "all" and not is_test_to_me else f"{len(targeted_uids_str)} aliases"
            print(f"[platform_admin] OneSignal broadcasting to {target_desc}... "
                  f"app_id={settings.mask_onesignal_app_id()}, auth=Key {settings.mask_onesignal_key()}")

            with httpx.Client(timeout=15.0) as client:
                res = client.post(onesignal_url, json=onesignal_payload, headers=headers)
                res_text = res.text
                try:
                    res_json = res.json()
                except Exception:
                    res_json = {}

                onesignal_id = res_json.get("id")
                onesignal_recipients = res_json.get("recipients", 0)
                os_errors = res_json.get("errors")
                os_warnings = res_json.get("warnings")

                # In OneSignal REST API, receiving a valid notification 'id' with 200/201 means
                # the notification is accepted and queued. Recipients are calculated asynchronously.
                if res.status_code in (200, 201) and bool(onesignal_id) and not os_errors:
                    onesignal_sent = True
                    print(f"[platform_admin] OneSignal broadcast SUCCESS: id={onesignal_id}, recipients={onesignal_recipients}, warnings={os_warnings}")
                else:
                    print(f"[platform_admin] OneSignal broadcast issue: status={res.status_code}, id={onesignal_id}, recipients={onesignal_recipients}, errors={os_errors}, warnings={os_warnings}, raw={res_text}")

                    # 1. Fallback for broadcast "all" if "Subscribed Users" had 0 subscribers or failed
                    if payload.audience == "all" and not is_test_to_me and not onesignal_sent:
                        for alt_segment in [["Active Users"], ["Total Subscriptions"], ["All"]]:
                            print(f"[platform_admin] Retrying broadcast with alternative segment: {alt_segment}...")
                            fb_seg_payload = dict(onesignal_payload)
                            fb_seg_payload["included_segments"] = alt_segment
                            fb_seg_payload["target_channel"] = "push"
                            res_fb_seg = client.post(onesignal_url, json=fb_seg_payload, headers=headers)
                            try:
                                fb_seg_json = res_fb_seg.json()
                            except Exception:
                                fb_seg_json = {}
                            fb_seg_id = fb_seg_json.get("id")
                            fb_seg_errors = fb_seg_json.get("errors")
                            if res_fb_seg.status_code in (200, 201) and bool(fb_seg_id) and not fb_seg_errors:
                                onesignal_sent = True
                                onesignal_id = fb_seg_id
                                onesignal_recipients = fb_seg_json.get("recipients", 0)
                                print(f"[platform_admin] OneSignal broadcast SUCCESS via segment {alt_segment}: id={onesignal_id}")
                                break
                            else:
                                print(f"[platform_admin] OneSignal segment {alt_segment} response: status={res_fb_seg.status_code}, id={fb_seg_id}, errors={fb_seg_errors}")

                        # 1b. If all segments failed/empty, fallback to targeting all user IDs directly via alias
                        if not onesignal_sent:
                            try:
                                all_u_rows = db.query(models.User.id).all()
                                all_uids_str = [str(r[0]) for r in all_u_rows if r[0]]
                                if all_uids_str:
                                    print(f"[platform_admin] Segments empty/failed. Retrying broadcast 'all' via {len(all_uids_str)} user aliases...")
                                    fb_all_payload = dict(onesignal_payload)
                                    fb_all_payload.pop("included_segments", None)
                                    fb_all_payload["include_aliases"] = {"external_id": all_uids_str[:2000]}
                                    fb_all_payload["target_channel"] = "push"
                                    res_fb_all = client.post(onesignal_url, json=fb_all_payload, headers=headers)
                                    try:
                                        fb_all_json = res_fb_all.json()
                                    except Exception:
                                        fb_all_json = {}
                                    fb_all_id = fb_all_json.get("id")
                                    fb_all_errors = fb_all_json.get("errors")
                                    if res_fb_all.status_code in (200, 201) and bool(fb_all_id) and not fb_all_errors:
                                        onesignal_sent = True
                                        onesignal_id = fb_all_id
                                        onesignal_recipients = fb_all_json.get("recipients", 0)
                                        print(f"[platform_admin] OneSignal broadcast SUCCESS via all user aliases: id={onesignal_id}")
                            except Exception as all_err:
                                print(f"[platform_admin] Error in all user fallback: {all_err}")

                    # 2. Fallback retry for targeted aliases with legacy include_external_user_ids (only if not already sent)
                    if targeted_uids_str and not onesignal_sent:
                        print(f"[platform_admin] Retrying targeted broadcast with legacy include_external_user_ids...")
                        fb_payload = dict(onesignal_payload)
                        fb_payload.pop("include_aliases", None)
                        fb_payload.pop("target_channel", None)
                        fb_payload["include_external_user_ids"] = targeted_uids_str
                        res_fb = client.post(onesignal_url, json=fb_payload, headers=headers)
                        try:
                            fb_json = res_fb.json()
                        except Exception:
                            fb_json = {}
                        fb_id = fb_json.get("id")
                        if res_fb.status_code in (200, 201) and bool(fb_id) and not fb_json.get("errors"):
                            onesignal_sent = True
                            onesignal_id = fb_id
                            onesignal_recipients = fb_json.get("recipients", 0)
                            print(f"[platform_admin] OneSignal targeted fallback SUCCESS: id={onesignal_id}")
                        else:
                            print(f"[platform_admin] OneSignal fallback response: status={res_fb.status_code}, id={fb_id}, errors={fb_json.get('errors')}")

    except Exception as os_ex:
        print(f"[platform_admin] OneSignal broadcast exception: {os_ex!r}")

    # ── 3. Direct FCM Device Token Broadcast (Exclusive Fallback when OneSignal does not deliver) ──
    sent_count = 0
    failure_count = 0
    dead_tokens = []
    token_strings = []

    if not onesignal_sent:
        if payload.audience == "all":
            tokens = db.query(models.DeviceToken).all()
        elif user_ids:
            tokens = db.query(models.DeviceToken).filter(models.DeviceToken.user_id.in_(user_ids)).all()
        else:
            tokens = []
        token_strings = [t.token for t in tokens if t.token]

        if token_strings:
            try:
                import firebase_admin
                from firebase_admin import messaging

                data_payload = {"route": payload.action_route or "/notifications"}

                chunk_size = 500
                for i in range(0, len(token_strings), chunk_size):
                    chunk = token_strings[i : i + chunk_size]
                    msg = messaging.MulticastMessage(
                        notification=messaging.Notification(
                            title=payload.title.strip(),
                            body=payload.body.strip(),
                            image=payload.image_url.strip() if payload.image_url else None,
                        ),
                        data=data_payload,
                        tokens=chunk,
                    )
                    response = messaging.send_each_for_multicast(msg)
                    sent_count += response.success_count
                    failure_count += response.failure_count

                    if response.failure_count > 0:
                        for idx, resp in enumerate(response.responses):
                            if not resp.success:
                                if getattr(resp.exception, "code", "") == "messaging/registration-token-not-registered":
                                    dead_tokens.append(chunk[idx])

                if dead_tokens:
                    db.query(models.DeviceToken).filter(models.DeviceToken.token.in_(dead_tokens)).delete(synchronize_session=False)
                    db.commit()

            except Exception as ex:
                print(f"[platform_admin] Direct FCM broadcast warning: {ex}")

    # ── 4. Record Broadcast Audit Log ─────────────────────────────────────────
    total_targeted = onesignal_recipients or len(token_strings) or (len(user_ids) if user_ids else 0)
    if not total_targeted and payload.audience == "all":
        try:
            total_targeted = db.query(models.User).count()
        except Exception:
            total_targeted = 0
    delivery_status = "test" if is_test_to_me else ("completed" if (onesignal_sent or sent_count > 0) else "failed")

    try:
        broadcast_record = models.NotificationBroadcast(
            sender_id=current_admin.id,
            sender_username=current_admin.username,
            title=payload.title.strip(),
            body=payload.body.strip(),
            subtitle=payload.subtitle.strip() if payload.subtitle else None,
            image_url=payload.image_url.strip() if payload.image_url else None,
            action_route=payload.action_route,
            action_button_label=payload.action_button_label,
            audience=payload.audience,
            targeted_devices_count=total_targeted,
            delivered_count=sent_count or total_targeted if onesignal_sent else 0,
            failed_count=failure_count,
            priority=payload.priority,
            ttl_seconds=payload.ttl_seconds,
            onesignal_id=onesignal_id,
            status=delivery_status,
        )
        db.add(broadcast_record)
        db.commit()
    except Exception as db_err:
        print(f"[platform_admin] Failed logging broadcast to database: {db_err}")
        db.rollback()

    if is_test_to_me:
        if onesignal_sent or sent_count > 0:
            status_msg = f"Test notification sent to account '{test_target_name}' on OneSignal."
        else:
            status_msg = (
                f"Test push dispatched, but user '{test_target_name}' has no active mobile subscription in OneSignal. "
                "Log into the NU-Front mobile app with this account to receive test pushes."
            )
    else:
        status_msg = f"Broadcast sent! Targeted ~{total_targeted:,} recipients (OneSignal: {'OK' if onesignal_sent else 'Standby'}, Direct FCM: {sent_count})."

    return {
        "message": status_msg,
        "devices_targeted": total_targeted,
        "sent_count": sent_count,
        "onesignal_sent": onesignal_sent,
        "onesignal_id": onesignal_id,
        "status": delivery_status,
    }


@router.get("/broadcast/history", response_model=BroadcastHistoryResponse)
def get_broadcast_history(
    page: int = Query(1, ge=1),
    limit: int = Query(10, ge=1, le=50),
    current_admin: models.User = Depends(get_current_super_admin),
    db: Session = Depends(get_db),
):
    """
    Returns a paginated audit log of all push notification broadcasts dispatched
    from the Super Admin Center.
    """
    query = db.query(models.NotificationBroadcast).order_by(desc(models.NotificationBroadcast.created_at))
    total = query.count()
    records = query.offset((page - 1) * limit).limit(limit).all()

    items = []
    for r in records:
        items.append(
            BroadcastHistoryItem(
                id=r.id,
                sender_username=r.sender_username,
                title=r.title,
                body=r.body,
                subtitle=r.subtitle,
                image_url=r.image_url,
                action_route=r.action_route,
                action_button_label=r.action_button_label,
                audience=r.audience,
                targeted_devices_count=r.targeted_devices_count or 0,
                delivered_count=r.delivered_count or 0,
                failed_count=r.failed_count or 0,
                priority=r.priority or 10,
                ttl_seconds=r.ttl_seconds or 86400,
                status=r.status or "completed",
                created_at=r.created_at.isoformat() if r.created_at else None,
            )
        )

    return BroadcastHistoryResponse(
        items=items,
        total=total,
        page=page,
        limit=limit,
    )



# ─────────────────────────────────────────────────────────────────────────────
# 6. SYSTEM HEALTH & DIAGNOSTICS
# ─────────────────────────────────────────────────────────────────────────────

@router.get("/health")
def platform_system_health(
    current_admin: models.User = Depends(get_current_super_admin),
    db: Session = Depends(get_db),
):
    """
    Checks database connection responsiveness, server timestamp, and active pool health.
    """
    t0 = time.time()
    try:
        from sqlalchemy import text
        db.execute(text("SELECT 1;"))
        db_latency_ms = round((time.time() - t0) * 1000, 2)
        db_status = "healthy"
    except Exception as ex:
        db_latency_ms = round((time.time() - t0) * 1000, 2)
        db_status = f"unhealthy: {ex}"

    return {
        "status": "online",
        "server_time_utc": datetime.now(timezone.utc).isoformat(),
        "database_status": db_status,
        "database_latency_ms": db_latency_ms,
        "super_admin": current_admin.username,
    }


@router.get("/onesignal/diagnostics")
def onesignal_diagnostics(
    current_admin: models.User = Depends(get_current_super_admin),
):
    """
    Directly queries OneSignal REST API to inspect:
    1. App configuration and active subscriber counts
    2. Exact segment names configured in OneSignal
    3. Last notifications sent (including successful dashboard messages)
    """
    import httpx
    settings = Settings()
    app_id = settings.get_onesignal_app_id()
    api_key = settings.get_onesignal_rest_api_key()

    if not app_id or not api_key:
        return {
            "error": "Missing credentials in Settings",
            "app_id_configured": bool(app_id),
            "api_key_configured": bool(api_key),
        }

    headers = {
        "Authorization": f"Key {api_key}",
        "Content-Type": "application/json; charset=utf-8",
    }

    result = {
        "app_id": settings.mask_onesignal_app_id(),
        "key": settings.mask_onesignal_key(),
    }

    with httpx.Client(timeout=15.0) as client:
        # 1. Fetch App Info & Subscribers
        try:
            r_app = client.get(f"https://api.onesignal.com/apps/{app_id}", headers=headers)
            result["app_info"] = r_app.json() if r_app.status_code == 200 else {"status": r_app.status_code, "text": r_app.text}
        except Exception as e:
            result["app_info"] = {"error": str(e)}

        # 2. Fetch Segments
        try:
            r_seg = client.get(f"https://api.onesignal.com/apps/{app_id}/segments", headers=headers)
            result["segments"] = r_seg.json() if r_seg.status_code == 200 else {"status": r_seg.status_code, "text": r_seg.text}
        except Exception as e:
            result["segments"] = {"error": str(e)}

        # 3. Fetch Recent Notifications
        try:
            r_notifs = client.get(f"https://api.onesignal.com/notifications?app_id={app_id}&limit=5", headers=headers)
            result["recent_notifications"] = r_notifs.json() if r_notifs.status_code == 200 else {"status": r_notifs.status_code, "text": r_notifs.text}
        except Exception as e:
            result["recent_notifications"] = {"error": str(e)}

    print(f"[platform_admin] OneSignal diagnostics fetched: app_name={result.get('app_info', {}).get('name') if isinstance(result.get('app_info'), dict) else 'N/A'}")
    return result


# ─────────────────────────────────────────────────────────────────────────────
# 10. AUDIO NARRATION BATCH QUEUE & COVERAGE MATRIX
# ─────────────────────────────────────────────────────────────────────────────

class AudioBatchQueueRequest(BaseModel):
    languages: List[str] = ["en", "ha", "fr"]
    course_id: Optional[UUID] = None
    force_regenerate: bool = False


class AudioQueueCoverageStats(BaseModel):
    en: int = 0
    ha: int = 0
    fr: int = 0
    total_narratable_lessons: int = 0
    en_pct: float = 0.0
    ha_pct: float = 0.0
    fr_pct: float = 0.0


class AudioQueueStatusResponse(BaseModel):
    status: str  # "idle", "running", "completed", "cancelled"
    started_at: Optional[str] = None
    completed_at: Optional[str] = None
    total_lessons: int = 0
    total_tasks: int = 0
    skipped_existing: int = 0
    queued_tasks: int = 0
    completed_tasks: int = 0
    failed_tasks: int = 0
    active_task: Optional[Dict[str, Any]] = None
    cancel_requested: bool = False
    languages: List[str] = []
    coverage: AudioQueueCoverageStats
    recent_logs: List[str] = []


_AUDIO_QUEUE_STATE: Dict[str, Any] = {
    "status": "idle",
    "started_at": None,
    "completed_at": None,
    "total_lessons": 0,
    "total_tasks": 0,
    "skipped_existing": 0,
    "queued_tasks": 0,
    "completed_tasks": 0,
    "failed_tasks": 0,
    "active_task": None,
    "cancel_requested": False,
    "languages": ["en", "ha", "fr"],
    "recent_logs": [],
}
_AUDIO_QUEUE_LOCK = asyncio.Lock()


def _get_audio_coverage_stats(db: Session, course_id: Optional[UUID] = None) -> AudioQueueCoverageStats:
    from routers.tts import UNSUPPORTED_LESSON_TYPES

    lesson_q = db.query(models.Lesson).filter(
        models.Lesson.type.notin_(UNSUPPORTED_LESSON_TYPES)
    )
    if course_id:
        lesson_q = lesson_q.join(
            models.Module, models.Lesson.module_id == models.Module.id
        ).filter(models.Module.course_id == course_id)

    total_lessons = lesson_q.count()

    cache_q = db.query(
        models.LessonAudioCache.language,
        func.count(models.LessonAudioCache.id),
    )
    if course_id:
        cache_q = cache_q.join(
            models.Lesson, models.LessonAudioCache.lesson_id == models.Lesson.id
        ).join(
            models.Module, models.Lesson.module_id == models.Module.id
        ).filter(models.Module.course_id == course_id)

    counts = dict(cache_q.group_by(models.LessonAudioCache.language).all())

    en_c = counts.get("en", 0)
    ha_c = counts.get("ha", 0)
    fr_c = counts.get("fr", 0)

    return AudioQueueCoverageStats(
        en=en_c,
        ha=ha_c,
        fr=fr_c,
        total_narratable_lessons=total_lessons,
        en_pct=round((en_c / total_lessons * 100), 1) if total_lessons > 0 else 0.0,
        ha_pct=round((ha_c / total_lessons * 100), 1) if total_lessons > 0 else 0.0,
        fr_pct=round((fr_c / total_lessons * 100), 1) if total_lessons > 0 else 0.0,
    )


async def _run_audio_queue_worker(task_list: List[Dict[str, Any]], languages: List[str]):
    """Background worker that synthesizes pending audio tasks with bounded concurrency."""
    from routers.tts import _background_synthesize_and_cache

    sem = asyncio.Semaphore(2)

    async def _process_single(task: Dict[str, Any]):
        if _AUDIO_QUEUE_STATE.get("cancel_requested"):
            return

        lid = task["lesson_id"]
        lang = task["lang"]
        title = task["title"]
        content_text = task["content_text"]
        content_hash = task["content_hash"]

        async with sem:
            if _AUDIO_QUEUE_STATE.get("cancel_requested"):
                return

            _AUDIO_QUEUE_STATE["active_task"] = {
                "lesson_id": lid,
                "title": title,
                "language": lang,
            }

            try:
                cdn_url = await _background_synthesize_and_cache(
                    lesson_id=lid,
                    title=title,
                    content_text=content_text,
                    lang=lang,
                    content_hash=content_hash,
                )
                if cdn_url:
                    _AUDIO_QUEUE_STATE["completed_tasks"] += 1
                    msg = f"Generated {lang.upper()} narration for '{title}'"
                    _AUDIO_QUEUE_STATE["recent_logs"].insert(0, msg)
                else:
                    _AUDIO_QUEUE_STATE["failed_tasks"] += 1
                    msg = f"Failed {lang.upper()} generation for '{title}' (empty stream)"
                    _AUDIO_QUEUE_STATE["recent_logs"].insert(0, msg)
            except Exception as ex:
                _AUDIO_QUEUE_STATE["failed_tasks"] += 1
                msg = f"Error {lang.upper()} generation for '{title}': {ex}"
                _AUDIO_QUEUE_STATE["recent_logs"].insert(0, msg)
            finally:
                if len(_AUDIO_QUEUE_STATE["recent_logs"]) > 50:
                    _AUDIO_QUEUE_STATE["recent_logs"] = _AUDIO_QUEUE_STATE["recent_logs"][:50]

    for t in task_list:
        if _AUDIO_QUEUE_STATE.get("cancel_requested"):
            break
        await _process_single(t)

    _AUDIO_QUEUE_STATE["status"] = "cancelled" if _AUDIO_QUEUE_STATE.get("cancel_requested") else "completed"
    _AUDIO_QUEUE_STATE["completed_at"] = datetime.now(timezone.utc).isoformat()
    _AUDIO_QUEUE_STATE["active_task"] = None


@router.post("/courses/audio/queue-all", status_code=status.HTTP_200_OK)
async def queue_all_lesson_audio(
    payload: AudioBatchQueueRequest,
    db: Session = Depends(get_db),
    current_admin: models.User = Depends(get_current_super_admin),
):
    """
    Triggers batch audio generation for all narratable lessons across requested languages.
    Strict Invariant: If a lesson and language already has a row in models.LessonAudioCache,
    it is immediately skipped unless force_regenerate=True is explicitly passed.
    """
    from routers.tts import (
        UNSUPPORTED_LESSON_TYPES,
        extract_lesson_narratable_text,
        compute_content_hash,
    )

    async with _AUDIO_QUEUE_LOCK:
        if _AUDIO_QUEUE_STATE.get("status") == "running":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="A batch audio generation queue is currently running. Please wait or cancel the active job.",
            )

        # 1. Fetch eligible lessons
        lesson_query = db.query(models.Lesson).filter(
            models.Lesson.type.notin_(UNSUPPORTED_LESSON_TYPES)
        )
        if payload.course_id:
            lesson_query = lesson_query.join(
                models.Module, models.Lesson.module_id == models.Module.id
            ).filter(models.Module.course_id == payload.course_id)

        all_lessons = lesson_query.all()
        total_lessons = len(all_lessons)

        target_langs = [l.lower().strip() for l in (payload.languages or ["en", "ha", "fr"]) if l in ("en", "ha", "fr")]
        if not target_langs:
            target_langs = ["en", "ha", "fr"]

        # 2. Pre-fetch existing caches in one bulk query for maximum performance
        existing_caches = db.query(
            models.LessonAudioCache.lesson_id,
            models.LessonAudioCache.language,
            models.LessonAudioCache.audio_url,
        ).filter(
            models.LessonAudioCache.language.in_(target_langs)
        ).all()
        existing_set = {
            (str(c.lesson_id), str(c.language).lower()): bool(c.audio_url)
            for c in existing_caches
        }

        tasks_to_run = []
        skipped_count = 0

        for lesson in all_lessons:
            lid_str = str(lesson.id)
            # Try extracting text
            try:
                narratable_text = extract_lesson_narratable_text(lesson)
                chash = compute_content_hash(narratable_text)
            except Exception:
                continue

            for lang in target_langs:
                key = (lid_str, lang)
                # Strict skip invariant: if row exists in DB and has valid audio_url, SKIP!
                if key in existing_set and existing_set[key] and not payload.force_regenerate:
                    skipped_count += 1
                    continue

                tasks_to_run.append({
                    "lesson_id": lid_str,
                    "title": lesson.title or "Lesson",
                    "content_text": narratable_text,
                    "content_hash": chash,
                    "lang": lang,
                })

        total_tasks = skipped_count + len(tasks_to_run)

        # 3. Initialize state
        _AUDIO_QUEUE_STATE.clear()
        _AUDIO_QUEUE_STATE.update({
            "status": "running" if tasks_to_run else "completed",
            "started_at": datetime.now(timezone.utc).isoformat(),
            "completed_at": datetime.now(timezone.utc).isoformat() if not tasks_to_run else None,
            "total_lessons": total_lessons,
            "total_tasks": total_tasks,
            "skipped_existing": skipped_count,
            "queued_tasks": len(tasks_to_run),
            "completed_tasks": 0,
            "failed_tasks": 0,
            "active_task": None,
            "cancel_requested": False,
            "languages": target_langs,
            "recent_logs": [
                f"Batch audio scan completed: {skipped_count} existing audio tracks skipped, {len(tasks_to_run)} queued for synthesis."
            ],
        })

        if tasks_to_run:
            asyncio.create_task(_run_audio_queue_worker(tasks_to_run, target_langs))

        coverage = _get_audio_coverage_stats(db, payload.course_id)

        return {
            "status": _AUDIO_QUEUE_STATE["status"],
            "total_lessons": total_lessons,
            "total_tasks": total_tasks,
            "skipped_existing": skipped_count,
            "queued_tasks": len(tasks_to_run),
            "languages": target_langs,
            "coverage": coverage.model_dump(),
            "message": f"Queue initiated: {skipped_count} skipped (already cached), {len(tasks_to_run)} queued for generation.",
        }


@router.get("/courses/audio/queue-status", response_model=AudioQueueStatusResponse)
def get_audio_queue_status(
    course_id: Optional[UUID] = Query(None),
    db: Session = Depends(get_db),
    current_admin: models.User = Depends(get_current_super_admin),
):
    """
    Returns real-time audio batch queue progress and platform-wide language coverage metrics.
    """
    coverage = _get_audio_coverage_stats(db, course_id)
    return AudioQueueStatusResponse(
        status=_AUDIO_QUEUE_STATE.get("status", "idle"),
        started_at=_AUDIO_QUEUE_STATE.get("started_at"),
        completed_at=_AUDIO_QUEUE_STATE.get("completed_at"),
        total_lessons=_AUDIO_QUEUE_STATE.get("total_lessons", 0),
        total_tasks=_AUDIO_QUEUE_STATE.get("total_tasks", 0),
        skipped_existing=_AUDIO_QUEUE_STATE.get("skipped_existing", 0),
        queued_tasks=_AUDIO_QUEUE_STATE.get("queued_tasks", 0),
        completed_tasks=_AUDIO_QUEUE_STATE.get("completed_tasks", 0),
        failed_tasks=_AUDIO_QUEUE_STATE.get("failed_tasks", 0),
        active_task=_AUDIO_QUEUE_STATE.get("active_task"),
        cancel_requested=_AUDIO_QUEUE_STATE.get("cancel_requested", False),
        languages=_AUDIO_QUEUE_STATE.get("languages", ["en", "ha", "fr"]),
        coverage=coverage,
        recent_logs=_AUDIO_QUEUE_STATE.get("recent_logs", []),
    )


@router.post("/courses/audio/queue-cancel")
def cancel_audio_queue(
    current_admin: models.User = Depends(get_current_super_admin),
):
    """
    Signals the active audio queue worker to gracefully stop further synthesis tasks.
    """
    if _AUDIO_QUEUE_STATE.get("status") == "running":
        _AUDIO_QUEUE_STATE["cancel_requested"] = True
        return {"message": "Audio queue cancellation requested. Active synthesis will stop safely."}
    return {"message": "No active audio queue is currently running."}


# ─────────────────────────────────────────────────────────────────────────────
# PLATFORM OBJECTIVES & MILESTONES ADMIN CRUD
# ─────────────────────────────────────────────────────────────────────────────

VALID_METRIC_TAXONOMY = {
    "streaks": {
        "metrics": {"login_streak"},
        "units": {"days"},
    },
    "courses": {
        "metrics": {"finish_course", "finish_module"},
        "units": {"courses", "modules"},
    },
    "self_study": {
        "metrics": {"practice_questions", "study_time"},
        "units": {"questions", "minutes"},
    },
    "duels": {
        "metrics": {"win_duel"},
        "units": {"duels"},
    },
    "sharing": {
        "metrics": {"share_pack"},
        "units": {"packs"},
    },
}


class PlatformObjectiveCreate(BaseModel):
    code: str
    title: str
    description: str
    category: str = "general"
    metric_event: Optional[str] = None
    target_value: int = 1
    target_unit: str = "count"
    coin_reward: int = 50
    badge_reward_slug: Optional[str] = None
    icon: str = "EMOJI_TROPHY"
    is_active: bool = True


class PlatformObjectiveUpdate(BaseModel):
    title: Optional[str] = None
    description: Optional[str] = None
    category: Optional[str] = None
    metric_event: Optional[str] = None
    target_value: Optional[int] = None
    target_unit: Optional[str] = None
    coin_reward: Optional[int] = None
    badge_reward_slug: Optional[str] = None
    icon: Optional[str] = None
    is_active: Optional[bool] = None


@router.get("/objectives")
def get_all_platform_objectives_admin(
    db: Session = Depends(get_db),
    current_admin: models.User = Depends(get_current_super_admin),
):
    """
    Returns all platform objectives with live completion and claim statistics for admin inspection.
    """
    objectives = db.query(models.PlatformObjective).order_by(models.PlatformObjective.created_at.desc()).all()

    # Pre-fetch completion and claim counts grouped by objective_code
    stats_rows = db.query(
        models.UserObjectiveProgress.objective_code,
        func.count(models.UserObjectiveProgress.id).filter(models.UserObjectiveProgress.is_completed == True).label("completed_count"),
        func.count(models.UserObjectiveProgress.id).filter(models.UserObjectiveProgress.is_claimed == True).label("claimed_count"),
    ).group_by(models.UserObjectiveProgress.objective_code).all()

    stats_map = {r.objective_code: (r.completed_count or 0, r.claimed_count or 0) for r in stats_rows}

    total_coins_distributed = 0
    items = []
    for obj in objectives:
        c_count, cl_count = stats_map.get(obj.code, (0, 0))
        distributed = cl_count * (obj.coin_reward or 0)
        total_coins_distributed += distributed
        items.append({
            "id": str(obj.id),
            "code": obj.code,
            "title": obj.title,
            "description": obj.description,
            "category": obj.category,
            "metric_event": getattr(obj, "metric_event", "general"),
            "target_value": obj.target_value,
            "target_unit": obj.target_unit,
            "coin_reward": obj.coin_reward,
            "badge_reward_slug": getattr(obj, "badge_reward_slug", None),
            "icon": obj.icon,
            "is_active": obj.is_active,
            "completions_count": c_count,
            "claimed_count": cl_count,
            "total_coins_awarded": distributed,
            "created_at": obj.created_at.isoformat() if obj.created_at else None,
        })

    return {
        "status": "success",
        "total_objectives": len(objectives),
        "total_active": len([o for o in objectives if o.is_active]),
        "total_coins_distributed": total_coins_distributed,
        "objectives": items,
    }


@router.post("/objectives")
def create_platform_objective_admin(
    payload: PlatformObjectiveCreate,
    db: Session = Depends(get_db),
    current_admin: models.User = Depends(get_current_super_admin),
):
    """
    Creates a new platform objective with validated category/metric taxonomy and Nu-Coin rewards.
    """
    clean_code = payload.code.strip().lower()
    clean_cat = payload.category.strip().lower() or "general"
    clean_unit = payload.target_unit.strip().lower() or "count"
    clean_metric = (payload.metric_event or "").strip().lower()

    # If metric_event not explicitly provided, infer from clean_code or taxonomy
    if not clean_metric:
        if clean_cat in VALID_METRIC_TAXONOMY:
            allowed_metrics = VALID_METRIC_TAXONOMY[clean_cat]["metrics"]
            if len(allowed_metrics) == 1:
                clean_metric = list(allowed_metrics)[0]
            else:
                clean_metric = clean_code
        else:
            clean_metric = clean_code

    # Validate against taxonomy if category is a recognized engine category
    if clean_cat in VALID_METRIC_TAXONOMY:
        allowed = VALID_METRIC_TAXONOMY[clean_cat]
        if clean_metric not in allowed["metrics"] and clean_code not in allowed["metrics"]:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid metric '{clean_metric}' for category '{clean_cat}'. Allowed metrics: {sorted(list(allowed['metrics']))}"
            )
        if clean_unit not in allowed["units"]:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid target unit '{clean_unit}' for category '{clean_cat}'. Allowed units: {sorted(list(allowed['units']))}"
            )

    existing = db.query(models.PlatformObjective).filter(models.PlatformObjective.code == clean_code).first()
    if existing:
        raise HTTPException(status_code=400, detail=f"Objective code '{clean_code}' already exists.")

    new_obj = models.PlatformObjective(
        code=clean_code,
        title=payload.title.strip(),
        description=payload.description.strip(),
        category=clean_cat,
        metric_event=clean_metric,
        target_value=max(1, payload.target_value),
        target_unit=clean_unit,
        coin_reward=max(0, payload.coin_reward),
        badge_reward_slug=payload.badge_reward_slug.strip() if payload.badge_reward_slug else None,
        icon=payload.icon.strip() or "EMOJI_TROPHY",
        is_active=payload.is_active,
    )
    db.add(new_obj)
    db.commit()
    db.refresh(new_obj)

    return {
        "status": "success",
        "message": f"Objective '{new_obj.title}' created successfully.",
        "objective_id": str(new_obj.id),
        "code": new_obj.code,
        "badge_reward_slug": new_obj.badge_reward_slug,
        "metric_event": new_obj.metric_event,
    }


@router.put("/objectives/{objective_id}")
def update_platform_objective_admin(
    objective_id: str,
    payload: PlatformObjectiveUpdate,
    db: Session = Depends(get_db),
    current_admin: models.User = Depends(get_current_super_admin),
):
    """
    Updates an existing platform objective's title, description, targets, reward, or active status.
    """
    try:
        obj_uuid = UUID(objective_id)
        obj = db.query(models.PlatformObjective).filter(models.PlatformObjective.id == obj_uuid).first()
    except Exception:
        obj = db.query(models.PlatformObjective).filter(models.PlatformObjective.code == objective_id).first()

    if not obj:
        raise HTTPException(status_code=404, detail="Objective not found.")

    if payload.title is not None:
        obj.title = payload.title.strip()
    if payload.description is not None:
        obj.description = payload.description.strip()
    if payload.category is not None:
        obj.category = payload.category.strip().lower()
    if payload.metric_event is not None:
        obj.metric_event = payload.metric_event.strip().lower()
    if payload.target_value is not None:
        obj.target_value = max(1, payload.target_value)
    if payload.target_unit is not None:
        obj.target_unit = payload.target_unit.strip().lower()
    if payload.coin_reward is not None:
        obj.coin_reward = max(0, payload.coin_reward)
    if payload.badge_reward_slug is not None:
        obj.badge_reward_slug = payload.badge_reward_slug.strip() if payload.badge_reward_slug else None
    if payload.icon is not None:
        obj.icon = payload.icon.strip()
    if payload.is_active is not None:
        obj.is_active = payload.is_active

    # Validate taxonomy on update if category is in taxonomy
    if obj.category in VALID_METRIC_TAXONOMY:
        allowed = VALID_METRIC_TAXONOMY[obj.category]
        if obj.metric_event not in allowed["metrics"] and obj.code not in allowed["metrics"]:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid metric '{obj.metric_event}' for category '{obj.category}'. Allowed metrics: {sorted(list(allowed['metrics']))}"
            )
        if obj.target_unit not in allowed["units"]:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid target unit '{obj.target_unit}' for category '{obj.category}'. Allowed units: {sorted(list(allowed['units']))}"
            )

    db.commit()
    db.refresh(obj)

    return {
        "status": "success",
        "message": f"Objective '{obj.title}' updated successfully.",
        "objective": {
            "id": str(obj.id),
            "code": obj.code,
            "title": obj.title,
            "description": obj.description,
            "category": obj.category,
            "metric_event": obj.metric_event,
            "target_value": obj.target_value,
            "target_unit": obj.target_unit,
            "coin_reward": obj.coin_reward,
            "icon": obj.icon,
            "is_active": obj.is_active,
        },
    }


@router.delete("/objectives/{objective_id}")
def delete_platform_objective_admin(
    objective_id: str,
    permanent: bool = Query(False, description="If True, permanently deletes the objective and cascades progress records."),
    db: Session = Depends(get_db),
    current_admin: models.User = Depends(get_current_super_admin),
):
    """
    Deactivates or permanently deletes a platform objective.
    When permanent=True, removes matching learner progress and deletes the objective row.
    When permanent=False, deactivates the objective so learners can no longer earn progress.
    """
    try:
        obj_uuid = UUID(objective_id)
        obj = db.query(models.PlatformObjective).filter(models.PlatformObjective.id == obj_uuid).first()
    except Exception:
        obj = db.query(models.PlatformObjective).filter(models.PlatformObjective.code == objective_id).first()

    if not obj:
        raise HTTPException(status_code=404, detail="Objective not found.")

    if permanent:
        db.query(models.UserObjectiveProgress).filter(models.UserObjectiveProgress.objective_code == obj.code).delete(synchronize_session=False)
        db.delete(obj)
        db.commit()
        return {"status": "success", "message": f"Objective '{obj.title}' permanently deleted.", "permanent": True}
    else:
        obj.is_active = False
        db.commit()
        return {"status": "success", "message": f"Objective '{obj.title}' deactivated (progress records preserved).", "permanent": False, "is_active": False}


@router.post("/objectives/{objective_id}/test-trigger")
def test_trigger_objective_notification(
    objective_id: str,
    db: Session = Depends(get_db),
    current_admin: models.User = Depends(get_current_super_admin),
):
    """
    Admin test endpoint: unconditionally triggers completion notification for this objective directly to the caller's account
    to test notification delivery, deep link, and claim flow e2e.
    """
    try:
        obj_uuid = UUID(objective_id)
        obj = db.query(models.PlatformObjective).filter(models.PlatformObjective.id == obj_uuid).first()
    except Exception:
        obj = db.query(models.PlatformObjective).filter(models.PlatformObjective.code == objective_id).first()

    if not obj:
        raise HTTPException(status_code=404, detail="Objective not found.")

    from datetime import datetime, timezone
    import time
    from services.notifications import dispatch_notification

    # 1. Reset progress on admin's account so it's completed and ready to claim
    prog = db.query(models.UserObjectiveProgress).filter(
        models.UserObjectiveProgress.user_id == current_admin.id,
        models.UserObjectiveProgress.objective_code == obj.code,
    ).first()

    if not prog:
        prog = models.UserObjectiveProgress(
            user_id=current_admin.id,
            objective_code=obj.code,
            current_value=obj.target_value,
            target_value=obj.target_value,
            is_completed=True,
            completed_at=datetime.now(timezone.utc),
            is_claimed=False,
        )
        db.add(prog)
    else:
        prog.current_value = obj.target_value
        prog.is_completed = True
        prog.completed_at = datetime.now(timezone.utc)
        prog.is_claimed = False

    db.commit()
    db.refresh(prog)

    # 2. Unconditionally dispatch notification directly to current_admin with unique collapse_id
    now_ts = int(time.time())
    test_collapse = f"test_obj_{obj.code}_{now_ts}"
    dispatched = dispatch_notification(
        db=db,
        recipient_user_ids=[current_admin.id],
        title=f"🏆 Objective Completed: {obj.title}!",
        body=f"You completed '{obj.title}'! Tap to claim your +{obj.coin_reward} Nu Credits reward.",
        category="objective_completed",
        collapse_id=test_collapse,
        data_payload={
            "type": "objective",
            "code": obj.code,
            "objective_code": obj.code,
            "objective_id": str(obj.id),
            "title": obj.title,
            "reward": obj.coin_reward,
            "reward_coins": obj.coin_reward,
            "action": "claim_objective",
        },
        allow_self_notify=True,
        bypass_dedup=True,
    )

    return {
        "status": "success",
        "message": f"Test completion alert dispatched for '{obj.title}'. Check in-app notifications and push alerts.",
        "dispatched_count": len(dispatched),
        "progress": {
            "current_value": prog.current_value,
            "target_value": obj.target_value,
            "is_completed": prog.is_completed,
            "is_claimed": prog.is_claimed,
        },
    }


# ─────────────────────────────────────────────────────────────────────────────
# 12. PROMO CODES, BADGES & CAMPUS AMBASSADORS CONTROL PLANE
# ─────────────────────────────────────────────────────────────────────────────

class AdminCreatePromoCodeRequest(BaseModel):
    code: str
    title: Optional[str] = None
    description: Optional[str] = None
    reward_coins: int = 0
    reward_ai_credits: int = 0
    reward_trial_days: int = 0
    reward_badge_slug: Optional[str] = None
    scoped_university: Optional[str] = None
    rewards: Optional[Dict[str, Any]] = None  # Flexible support for nested rewards payload
    max_uses: Optional[int] = None
    expires_at: Optional[datetime] = None
    is_active: bool = True


class AdminCreateBadgeRequest(BaseModel):
    slug: str
    name: str
    description: Optional[str] = None
    icon: str = "STAR_ROUNDED"
    color_hex: str = "#4CAF50"
    gradient_start: Optional[str] = None
    gradient_end: Optional[str] = None
    is_automated: bool = False


class AdminUpdateBadgeRequest(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    icon: Optional[str] = None
    color_hex: Optional[str] = None
    gradient_start: Optional[str] = None
    gradient_end: Optional[str] = None
    is_automated: Optional[bool] = None


class AdminAwardBadgeRequest(BaseModel):
    badge_slug: str
    is_primary: bool = False


class AdminInviteAmbassadorRequest(BaseModel):
    email: str
    university: str
    notes: Optional[str] = None
    assigned_promo_code_id: Optional[UUID] = None


class AdminUpdateAmbassadorStatusRequest(BaseModel):
    status: str


# ── Promo Codes Management ───────────────────────────────────────────────────

@router.get("/promo-codes")
def list_promo_codes_admin(
    db: Session = Depends(get_db),
    current_admin: models.User = Depends(get_current_super_admin),
):
    """Returns all promo codes with redemption counts, limits, and ambassador attribution."""
    codes = db.query(models.PromoCode).order_by(models.PromoCode.created_at.desc()).all()
    results = []
    for c in codes:
        amb_name = "—"
        if c.ambassador:
            amb_name = f"{c.ambassador.first_name or ''} {c.ambassador.last_name or ''}".strip() or c.ambassador.username or "—"

        reward_dict = {
            "coins": c.reward_coins,
            "ai_credits": c.reward_ai_credits,
            "trial_days": c.reward_trial_days,
            "badge_slug": c.reward_badge_slug,
            "scoped_university": c.scoped_university,
        }

        results.append({
            "id": str(c.id),
            "code": c.code,
            "title": c.title,
            "description": c.description,
            "rewards": reward_dict,
            "reward_coins": c.reward_coins,
            "reward_ai_credits": c.reward_ai_credits,
            "reward_trial_days": c.reward_trial_days,
            "reward_badge_slug": c.reward_badge_slug,
            "scoped_university": c.scoped_university,
            "ambassador_id": str(c.ambassador_id) if c.ambassador_id else None,
            "ambassador_name": amb_name,
            "ambassador_coin_reward": c.ambassador_coin_reward,
            "referral_bonus_coins": c.ambassador_coin_reward,
            "max_uses": c.max_uses,
            "uses_count": c.uses_count or 0,
            "times_used": c.uses_count or 0,
            "expires_at": c.expires_at.isoformat() if c.expires_at else None,
            "is_active": c.is_active,
            "created_at": c.created_at.isoformat() if c.created_at else None,
        })

    return {
        "status": "success",
        "total": len(results),
        "promo_codes": results,
    }


@router.post("/promo-codes")
def create_promo_code_admin(
    payload: AdminCreatePromoCodeRequest,
    db: Session = Depends(get_db),
    current_admin: models.User = Depends(get_current_super_admin),
):
    """Creates a new general or university-scoped promo code with configurable rewards."""
    clean_code = payload.code.strip().upper()
    if not clean_code:
        raise HTTPException(status_code=400, detail="Promo code string cannot be empty.")

    existing = db.query(models.PromoCode).filter(models.PromoCode.code == clean_code).first()
    if existing:
        raise HTTPException(status_code=400, detail=f"Promo code '{clean_code}' already exists.")

    # Extract rewards from nested dict if provided, else use flat fields
    reward_coins = max(0, payload.reward_coins)
    reward_ai_credits = max(0, payload.reward_ai_credits)
    reward_trial_days = max(0, payload.reward_trial_days)
    reward_badge_slug = payload.reward_badge_slug.strip() if payload.reward_badge_slug else None
    scoped_university = normalize_university_name(payload.scoped_university)

    if payload.rewards and isinstance(payload.rewards, dict):
        if "coins" in payload.rewards:
            reward_coins = max(0, int(payload.rewards["coins"] or 0))
        if "ai_credits" in payload.rewards:
            reward_ai_credits = max(0, int(payload.rewards["ai_credits"] or 0))
        if "trial_days" in payload.rewards:
            reward_trial_days = max(0, int(payload.rewards["trial_days"] or 0))
        if "badge_slug" in payload.rewards and payload.rewards["badge_slug"]:
            reward_badge_slug = str(payload.rewards["badge_slug"]).strip()
        if "scoped_university" in payload.rewards and payload.rewards["scoped_university"]:
            scoped_university = normalize_university_name(str(payload.rewards["scoped_university"]))

    # Validate badge if specified
    if reward_badge_slug:
        b_exists = db.query(models.MemberBadge).filter(models.MemberBadge.slug == reward_badge_slug).first()
        if not b_exists:
            raise HTTPException(status_code=400, detail=f"Badge with slug '{reward_badge_slug}' does not exist.")

    code_title = payload.title.strip() if payload.title and payload.title.strip() else clean_code

    new_promo = models.PromoCode(
        code=clean_code,
        title=code_title,
        description=payload.description.strip() if payload.description else None,
        reward_coins=reward_coins,
        reward_ai_credits=reward_ai_credits,
        reward_trial_days=reward_trial_days,
        reward_badge_slug=reward_badge_slug,
        scoped_university=scoped_university,
        max_uses=payload.max_uses if (payload.max_uses and payload.max_uses > 0) else None,
        expires_at=payload.expires_at,
        is_active=payload.is_active,
    )
    db.add(new_promo)
    db.commit()
    db.refresh(new_promo)

    return {
        "status": "success",
        "message": f"Promo code '{new_promo.code}' created successfully.",
        "promo_code_id": str(new_promo.id),
        "code": new_promo.code,
    }


@router.put("/promo-codes/{code_id}/toggle-active")
def toggle_promo_code_active_admin(
    code_id: UUID,
    db: Session = Depends(get_db),
    current_admin: models.User = Depends(get_current_super_admin),
):
    """Toggles active/disabled status for a promo code."""
    promo = db.query(models.PromoCode).filter(models.PromoCode.id == code_id).first()
    if not promo:
        raise HTTPException(status_code=404, detail="Promo code not found.")

    promo.is_active = not promo.is_active
    db.commit()
    db.refresh(promo)

    status_str = "activated" if promo.is_active else "deactivated"
    return {
        "status": "success",
        "message": f"Promo code '{promo.code}' has been {status_str}.",
        "is_active": promo.is_active,
    }


@router.delete("/promo-codes/{code_id}")
def delete_promo_code_admin(
    code_id: UUID,
    db: Session = Depends(get_db),
    current_admin: models.User = Depends(get_current_super_admin),
):
    """Deletes a promo code and its redemption logs."""
    promo = db.query(models.PromoCode).filter(models.PromoCode.id == code_id).first()
    if not promo:
        raise HTTPException(status_code=404, detail="Promo code not found.")

    db.delete(promo)
    db.commit()

    return {
        "status": "success",
        "message": f"Promo code '{promo.code}' has been deleted.",
    }


# ── Badges Management ────────────────────────────────────────────────────────

@router.get("/badges")
def list_badges_admin(
    db: Session = Depends(get_db),
    current_admin: models.User = Depends(get_current_super_admin),
):
    """Returns all badges registered in the system."""
    from services.promo_service import seed_default_badges_if_empty
    seed_default_badges_if_empty(db)

    badges = db.query(models.MemberBadge).order_by(models.MemberBadge.created_at.asc()).all()
    results = [
        {
            "id": str(b.id),
            "slug": b.slug,
            "name": b.name,
            "description": b.description,
            "icon": b.icon,
            "color_hex": b.color_hex,
            "gradient_start": b.gradient_start,
            "gradient_end": b.gradient_end,
            "is_automated": b.is_automated,
            "created_at": b.created_at.isoformat() if b.created_at else None,
        }
        for b in badges
    ]

    return {
        "status": "success",
        "total": len(results),
        "badges": results,
    }


@router.post("/badges")
def create_badge_admin(
    payload: AdminCreateBadgeRequest,
    db: Session = Depends(get_db),
    current_admin: models.User = Depends(get_current_super_admin),
):
    """Creates a new custom badge."""
    clean_slug = payload.slug.strip().lower()
    if not clean_slug:
        raise HTTPException(status_code=400, detail="Badge slug cannot be empty.")

    existing = db.query(models.MemberBadge).filter(models.MemberBadge.slug == clean_slug).first()
    if existing:
        raise HTTPException(status_code=400, detail=f"Badge with slug '{clean_slug}' already exists.")

    new_badge = models.MemberBadge(
        slug=clean_slug,
        name=payload.name.strip(),
        description=payload.description.strip() if payload.description else None,
        icon=payload.icon.strip() or "STAR_ROUNDED",
        color_hex=payload.color_hex.strip() or "#4CAF50",
        gradient_start=payload.gradient_start,
        gradient_end=payload.gradient_end,
        is_automated=payload.is_automated,
    )
    db.add(new_badge)
    db.commit()
    db.refresh(new_badge)

    return {
        "status": "success",
        "message": f"Badge '{new_badge.name}' created successfully.",
        "badge_id": str(new_badge.id),
        "slug": new_badge.slug,
    }


@router.put("/badges/{badge_id}")
def update_badge_admin(
    badge_id: UUID,
    payload: AdminUpdateBadgeRequest,
    db: Session = Depends(get_db),
    current_admin: models.User = Depends(get_current_super_admin),
):
    """Updates custom badge details (name, description, icon, color, gradients, automated status)."""
    badge = db.query(models.MemberBadge).filter(models.MemberBadge.id == badge_id).first()
    if not badge:
        raise HTTPException(status_code=404, detail="Badge not found.")

    if payload.name is not None:
        badge.name = payload.name.strip()
    if payload.description is not None:
        badge.description = payload.description.strip() or None
    if payload.icon is not None:
        badge.icon = payload.icon.strip() or "STAR_ROUNDED"
    if payload.color_hex is not None:
        badge.color_hex = payload.color_hex.strip() or "#4CAF50"
    if payload.gradient_start is not None:
        badge.gradient_start = payload.gradient_start.strip() or None
    if payload.gradient_end is not None:
        badge.gradient_end = payload.gradient_end.strip() or None
    if payload.is_automated is not None:
        badge.is_automated = payload.is_automated

    db.commit()
    db.refresh(badge)
    return {
        "status": "success",
        "message": f"Badge '{badge.name}' updated successfully.",
        "badge": {
            "id": str(badge.id),
            "slug": badge.slug,
            "name": badge.name,
            "description": badge.description,
            "icon": badge.icon,
            "color_hex": badge.color_hex,
            "gradient_start": badge.gradient_start,
            "gradient_end": badge.gradient_end,
            "is_automated": badge.is_automated,
        }
    }


@router.delete("/badges/{badge_id}")
def delete_badge_admin(
    badge_id: UUID,
    db: Session = Depends(get_db),
    current_admin: models.User = Depends(get_current_super_admin),
):
    """Deletes a badge and cascades removal of associated user badge records."""
    badge = db.query(models.MemberBadge).filter(models.MemberBadge.id == badge_id).first()
    if not badge:
        raise HTTPException(status_code=404, detail="Badge not found.")

    # Remove all user awards of this badge first to avoid orphaned references
    db.query(models.UserBadge).filter(models.UserBadge.badge_id == badge.id).delete(synchronize_session=False)

    db.delete(badge)
    db.commit()
    return {
        "status": "success",
        "message": f"Badge '{badge.name}' ({badge.slug}) deleted successfully.",
        "badge_id": str(badge_id),
    }


@router.post("/users/{user_id}/award-badge")
def award_badge_to_user_admin(
    user_id: UUID,
    payload: AdminAwardBadgeRequest,
    db: Session = Depends(get_db),
    current_admin: models.User = Depends(get_current_super_admin),
):
    """Directly awards a badge to any learner's account."""
    user = db.query(models.User).filter(models.User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User account not found.")

    badge = db.query(models.MemberBadge).filter(models.MemberBadge.slug == payload.badge_slug.strip().lower()).first()
    if not badge:
        raise HTTPException(status_code=404, detail=f"Badge '{payload.badge_slug}' not found.")

    existing_ub = db.query(models.UserBadge).filter(
        models.UserBadge.user_id == user_id,
        models.UserBadge.badge_id == badge.id
    ).first()

    if existing_ub:
        if payload.is_primary and not existing_ub.is_primary:
            db.query(models.UserBadge).filter(
                models.UserBadge.user_id == user_id,
                models.UserBadge.is_primary == True
            ).update({"is_primary": False})
            existing_ub.is_primary = True
            db.commit()
        return {
            "status": "success",
            "message": f"User already owns '{badge.name}' badge.",
            "badge_id": str(badge.id),
        }

    if payload.is_primary:
        db.query(models.UserBadge).filter(
            models.UserBadge.user_id == user_id,
            models.UserBadge.is_primary == True
        ).update({"is_primary": False})

    new_ub = models.UserBadge(
        user_id=user_id,
        badge_id=badge.id,
        is_primary=payload.is_primary
    )
    db.add(new_ub)
    db.commit()

    return {
        "status": "success",
        "message": f"Successfully awarded '{badge.name}' badge to {user.username}.",
        "badge_id": str(badge.id),
    }


# ── Campus Ambassadors Management ─────────────────────────────────────────────

@router.get("/ambassadors")
def list_campus_ambassadors_admin(
    db: Session = Depends(get_db),
    current_admin: models.User = Depends(get_current_super_admin),
):
    """Lists all registered and invited campus ambassadors with university & referral metrics."""
    from services.ambassador_service import list_campus_ambassadors
    items = list_campus_ambassadors(db)
    return {
        "status": "success",
        "total": len(items),
        "ambassadors": items,
    }


@router.post("/ambassadors/invite")
def invite_campus_ambassador_admin(
    payload: AdminInviteAmbassadorRequest,
    db: Session = Depends(get_db),
    current_admin: models.User = Depends(get_current_super_admin),
):
    clean_notes = payload.notes.strip() if payload.notes and payload.notes.strip() else None
    clean_uni = normalize_university_name(payload.university) or (payload.university or "").strip()

    ambassador = invite_campus_ambassador(
        db=db,
        email=payload.email,
        university=clean_uni,
        notes=clean_notes,
        assigned_promo_code_id=payload.assigned_promo_code_id,
    )
    return {
        "status": "success",
        "message": f"Campus Ambassador invitation sent to {ambassador.email} for {ambassador.university}.",
        "ambassador_id": str(ambassador.id),
        "email": ambassador.email,
        "university": ambassador.university,
        "status_code": ambassador.status,
    }


@router.get("/ambassadors/applications")
def list_ambassador_applications_admin(
    status_filter: Optional[str] = Query(None, alias="status"),
    db: Session = Depends(get_db),
    current_admin: models.User = Depends(get_current_super_admin),
):
    """
    Lists all campus ambassador applications with joined platform learner stats (courses enrolled, coins, etc.).
    """
    from services.ambassador_service import list_ambassador_applications_admin as list_apps
    items = list_apps(db, status_filter=status_filter)
    return {
        "status": "success",
        "total": len(items),
        "applications": items,
    }


@router.post("/ambassadors/applications/{application_id}/approve")
def approve_ambassador_application_admin(
    application_id: UUID,
    db: Session = Depends(get_db),
    current_admin: models.User = Depends(get_current_super_admin),
):
    """
    Approves a campus ambassador application and dispatches the activation invitation email.
    """
    from services.ambassador_service import review_ambassador_application
    result = review_ambassador_application(db, application_id, action="approve", admin_user_id=current_admin.id)
    return result


@router.post("/ambassadors/applications/{application_id}/reject")
def reject_ambassador_application_admin(
    application_id: UUID,
    db: Session = Depends(get_db),
    current_admin: models.User = Depends(get_current_super_admin),
):
    """
    Rejects a campus ambassador application.
    """
    from services.ambassador_service import review_ambassador_application
    result = review_ambassador_application(db, application_id, action="reject", admin_user_id=current_admin.id)
    return result


@router.put("/ambassadors/{ambassador_id}/status")
def update_ambassador_status_admin(
    ambassador_id: UUID,
    payload: AdminUpdateAmbassadorStatusRequest,
    db: Session = Depends(get_db),
    current_admin: models.User = Depends(get_current_super_admin),
):
    """Updates the status of a campus ambassador ('active', 'suspended', 'declined', 'invited')."""
    from services.ambassador_service import toggle_ambassador_status
    res = toggle_ambassador_status(db, ambassador_id, payload.status)
    return res



