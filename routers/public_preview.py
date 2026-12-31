from uuid import UUID
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func
from sqlalchemy.orm import Session, joinedload
import models
from database import get_db

router = APIRouter(prefix="/public/preview", tags=["Public Share Previews"])


@router.get("/course/{course_id}")
def get_public_course_preview(course_id: UUID, db: Session = Depends(get_db)):
    course = (
        db.query(models.Course)
        .options(
            joinedload(models.Course.organisation),
            joinedload(models.Course.category),
        )
        .filter(models.Course.id == course_id)
        .first()
    )
    if not course or str(course.public or "false").strip().lower() == "false":
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Course not found")

    modules_count = (
        db.query(func.count(models.Module.id))
        .filter(models.Module.course_id == course.id)
        .scalar()
        or 0
    )
    students_count = (
        db.query(func.count(models.Enrollment.student_id))
        .filter(models.Enrollment.course_id == course.id)
        .scalar()
        or 0
    )

    return {
        "kind": "course",
        "id": str(course.id),
        "title": course.name,
        "description": course.description or "",
        "image_url": course.image_url or (course.organisation.logo if course.organisation else None),
        "org_name": course.organisation.name if course.organisation else None,
        "category_name": course.category.name if course.category else None,
        "modules_count": int(modules_count),
        "students_count": int(students_count),
        "rating": round(float(course.rating), 1) if course.rating else None,
    }


@router.get("/playlist/{playlist_id}")
def get_public_playlist_preview(playlist_id: UUID, db: Session = Depends(get_db)):
    playlist = db.query(models.Playlist).filter(models.Playlist.id == playlist_id).first()
    if not playlist:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Playlist not found")

    org = (
        db.query(models.Organisation)
        .filter(models.Organisation.id == playlist.org_id)
        .first()
        if playlist.org_id
        else None
    )
    courses_count = (
        db.query(func.count(models.PlaylistCourse.course_id))
        .filter(models.PlaylistCourse.playlist_id == playlist.id)
        .scalar()
        or 0
    )
    students_count = (
        db.query(func.count(models.PlaylistEnrollment.id))
        .filter(models.PlaylistEnrollment.playlist_id == playlist.id)
        .scalar()
        or 0
    )

    return {
        "kind": "playlist",
        "id": str(playlist.id),
        "title": playlist.name,
        "description": playlist.description or "",
        "image_url": playlist.image_url or (org.logo if org else None),
        "org_name": org.name if org else None,
        "courses_count": int(courses_count),
        "students_count": int(students_count),
    }


@router.get("/profile/{identifier}")
def get_public_profile_preview(identifier: str, db: Session = Depends(get_db)):
    user = None
    try:
        uid = UUID(identifier)
        user = db.query(models.User).filter(models.User.id == uid).first()
    except (ValueError, TypeError):
        user = None

    if not user:
        user = db.query(models.User).filter(models.User.username == identifier).first()

    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    active_count = (
        db.query(func.count(models.Enrollment.course_id))
        .filter(
            models.Enrollment.student_id == user.id,
            models.Enrollment.completed_at.is_(None),
        )
        .scalar()
        or 0
    )
    finished_count = (
        db.query(func.count(models.Enrollment.course_id))
        .filter(
            models.Enrollment.student_id == user.id,
            models.Enrollment.completed_at.isnot(None),
        )
        .scalar()
        or 0
    )

    full_name = f"{user.first_name or ''} {user.last_name or ''}".strip() or user.username
    return {
        "kind": "profile",
        "id": str(user.id),
        "full_name": full_name,
        "username": user.username,
        "university": user.university,
        "streak": int(user.streak or 0),
        "active_count": int(active_count),
        "finished_count": int(finished_count),
        "image_url": user.profile_picture_url,
    }


@router.get("/space/{space_id}")
def get_public_space_preview(space_id: UUID, db: Session = Depends(get_db)):
    space = (
        db.query(models.CourseSpace)
        .options(joinedload(models.CourseSpace.organisation))
        .filter(models.CourseSpace.id == space_id)
        .first()
    )
    if not space:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Course space not found")

    members_count = (
        db.query(func.count(models.CourseSpaceMember.id))
        .filter(models.CourseSpaceMember.space_id == space.id)
        .scalar()
        or 0
    )
    courses_count = (
        db.query(func.count(models.CourseSpaceCourse.id))
        .filter(models.CourseSpaceCourse.space_id == space.id)
        .scalar()
        or 0
    )

    return {
        "kind": "space",
        "id": str(space.id),
        "title": space.name,
        "description": space.description or "",
        "code": space.code,
        "is_open": bool(space.is_open),
        "image_url": space.banner_url or (space.organisation.logo if space.organisation else None),
        "org_name": space.organisation.name if space.organisation else None,
        "members_count": int(members_count),
        "courses_count": int(courses_count),
    }


@router.get("/cohort/{cohort_id}")
def get_public_cohort_preview(cohort_id: UUID, db: Session = Depends(get_db)):
    cohort = (
        db.query(models.Cohort)
        .options(joinedload(models.Cohort.organisation))
        .filter(models.Cohort.id == cohort_id)
        .first()
    )
    if not cohort:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Cohort not found")

    courses_count = (
        db.query(func.count(models.CohortCourse.id))
        .filter(models.CohortCourse.cohort_id == cohort.id)
        .scalar()
        or 0
    )

    return {
        "kind": "cohort",
        "id": str(cohort.id),
        "title": cohort.name,
        "description": cohort.description or "",
        "status": cohort.status,
        "image_url": cohort.banner_url or (cohort.organisation.logo if cohort.organisation else None),
        "org_name": cohort.organisation.name if cohort.organisation else None,
        "courses_count": int(courses_count),
    }


@router.get("/invite/{token}")
def get_public_invite_preview(token: UUID, db: Session = Depends(get_db)):
    invite = db.query(models.Invitations).filter(models.Invitations.id == token).first()
    if not invite:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invitation not found")

    org = (
        db.query(models.Organisation)
        .filter(models.Organisation.id == invite.organisation_id)
        .first()
    )
    return {
        "kind": "invite",
        "id": str(invite.id),
        "org_name": org.name if org else "an Organisation",
        "image_url": org.logo if org else None,
        "role": invite.role or "member",
    }
