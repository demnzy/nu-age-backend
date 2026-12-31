import io
import uuid
from datetime import datetime
from uuid import UUID

import fitz  # PyMuPDF
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session, joinedload

import models
from database import get_db
from services import auth
from services.bunny_service import upload_bytes_to_bunny

router = APIRouter(prefix="/certificates", tags=["Certificates"])

PORTAL_BASE_URL = "https://learn.nu-age.com.ng"


def _build_verify_url(credential_id: str) -> str:
    return f"{PORTAL_BASE_URL}/verify/{credential_id}"


def _build_qr_png_bytes(url: str) -> bytes | None:
    try:
        import segno
        qr = segno.make(url, error="m")
        buf = io.BytesIO()
        qr.save(buf, kind="png", scale=4, border=1, dark="#035800", light="#FFFFFF")
        return buf.getvalue()
    except Exception:
        return None


@router.get("/verify/{credential_id}")
def verify_certificate_public(
    credential_id: str,
    db: Session = Depends(get_db),
):
    """
    Public, no-auth credential verification endpoint for LinkedIn 'Show credential',
    QR code scans, and employer verification links.
    """
    clean_id = (credential_id or "").strip().upper()
    if not clean_id:
        raise HTTPException(status_code=404, detail="Invalid credential ID.")

    enrollment = (
        db.query(models.Enrollment)
        .options(
            joinedload(models.Enrollment.student),
            joinedload(models.Enrollment.course).joinedload(models.Course.organisation),
        )
        .filter(func.upper(models.Enrollment.credential_id) == clean_id)
        .first()
    )

    if not enrollment or not enrollment.certificate_url:
        raise HTTPException(status_code=404, detail="Credential not found or not verified.")

    student = enrollment.student
    course = enrollment.course
    org = course.organisation if course else None

    student_name = (
        f"{student.first_name or ''} {student.last_name or ''}".strip()
        if student
        else "Nu Age Learner"
    ) or "Nu Age Learner"

    issued_dt = enrollment.completed_at or datetime.utcnow()
    org_name = org.name if org else "Nu Age"
    org_logo_url = getattr(org, "logo_url", None) if org else None
    course_cover_url = getattr(course, "image_url", None) if course else None

    return {
        "valid": True,
        "credential_id": enrollment.credential_id,
        "student_name": student_name,
        "course_id": str(enrollment.course_id),
        "course_name": course.name if course else "Nu Age Course",
        "course_cover_url": course_cover_url,
        "org_name": org_name,
        "org_logo_url": org_logo_url,
        "issued_at": issued_dt.isoformat() if hasattr(issued_dt, "isoformat") else str(issued_dt),
        "issue_year": issued_dt.year if hasattr(issued_dt, "year") else datetime.utcnow().year,
        "issue_month": issued_dt.month if hasattr(issued_dt, "month") else datetime.utcnow().month,
        "certificate_url": enrollment.certificate_url,
        "verify_url": _build_verify_url(enrollment.credential_id),
    }


@router.post("/{course_id}/generate")
async def generate_and_upload_certificate(
    course_id: UUID,
    user=Depends(auth.get_current_user),
    db: Session = Depends(get_db),
):
    # 1. Verify Enrollment
    enrollment = db.query(models.Enrollment).filter_by(
        student_id=user.id, course_id=course_id
    ).first()

    if not enrollment:
        raise HTTPException(status_code=403, detail="Not enrolled in this course.")

    course = (
        db.query(models.Course)
        .options(joinedload(models.Course.organisation))
        .filter_by(id=course_id)
        .first()
    )
    if not course:
        raise HTTPException(status_code=404, detail="Course not found.")

    # 2. Enforce Course auto_certificate setting
    if course.auto_certificate is False:
        raise HTTPException(
            status_code=403,
            detail="This course is not configured to issue certificates.",
        )

    if enrollment.certificate_url:
        if (enrollment.progress or 0) < 100.0 or not enrollment.completed_at:
            enrollment.progress = 100.0
            if not enrollment.completed_at:
                enrollment.completed_at = func.now()
            db.commit()
        return {
            "message": "Certificate already generated",
            "url": enrollment.certificate_url,
            "credential_id": enrollment.credential_id,
            "verify_url": _build_verify_url(enrollment.credential_id) if enrollment.credential_id else None,
        }

    org = course.organisation
    org_name = org.name if org else "Nu Age"
    student_name = f"{user.first_name or ''} {user.last_name or ''}".strip() or "Nu Age Learner"
    credential_id = f"NU-{str(uuid.uuid4())[:8].upper()}"
    verify_url = _build_verify_url(credential_id)
    completion_date = datetime.now().strftime("%B %d, %Y")

    # 3. PDF Stamping Pipeline (Default Nu Age PDF Template + Verification QR)
    try:
        template_path = "templates/Course_certificate.pdf"
        doc = fitz.open(template_path)
        page = doc[0]

        # Student Name
        name_rect = fitz.Rect(0, 235, 842, 310)
        page.insert_textbox(
            name_rect,
            student_name,
            fontsize=38,
            fontname="tiit",
            color=(0.1, 0.1, 0.1),
            align=fitz.TEXT_ALIGN_CENTER,
        )

        # Course Name
        course_rect = fitz.Rect(0, 375, 842, 415)
        page.insert_textbox(
            course_rect,
            course.name,
            fontsize=18,
            fontname="tibo",
            color=(0.01, 0.35, 0.0),
            align=fitz.TEXT_ALIGN_CENTER,
        )

        # Organization Line
        org_rect = fitz.Rect(0, 415, 842, 435)
        page.insert_textbox(
            org_rect,
            f"Offered by {org_name}",
            fontsize=10,
            fontname="helv",
            color=(0.53, 0.50, 0.44),
            align=fitz.TEXT_ALIGN_CENTER,
        )

        # Completion Date
        date_rect = fitz.Rect(100, 490, 217, 510)
        page.insert_textbox(
            date_rect,
            completion_date,
            fontsize=10,
            fontname="hebo",
            color=(0.26, 0.26, 0.26),
            align=fitz.TEXT_ALIGN_CENTER,
        )

        # Credential ID
        id_rect = fitz.Rect(455, 560, 740, 575)
        page.insert_textbox(
            id_rect,
            f"{credential_id}  |  {verify_url}",
            fontsize=7.5,
            fontname="helv",
            color=(0.45, 0.45, 0.45),
            align=fitz.TEXT_ALIGN_LEFT,
        )

        # Embedded Verification QR Code (bottom-right)
        qr_bytes = _build_qr_png_bytes(verify_url)
        if qr_bytes:
            qr_rect = fitz.Rect(748, 492, 810, 554)
            page.insert_image(qr_rect, stream=qr_bytes)

        asset_bytes = doc.write()
        doc.close()
    except Exception as e:
        print(f"[CERTIFICATE] Template stamping failed: {e}")
        raise HTTPException(status_code=500, detail="Failed to process certificate template.")

    # 4. Upload to Bunny Storage & Commit
    safe_name = f"certificate_{credential_id}.pdf"
    folder_path = f"courses/{str(course_id)}/certificates"

    try:
        cert_url = await upload_bytes_to_bunny(asset_bytes, safe_name, folder_path)
        enrollment.certificate_url = cert_url
        enrollment.credential_id = credential_id
        enrollment.progress = 100.0
        if not enrollment.completed_at:
            enrollment.completed_at = func.now()
        try:
            from services import coin_service
            coin_service.record_metric_event(db, user.id, "finish_course", 1)
        except Exception as ex:
            print(f"[OBJECTIVES] Error tracking finish_course in certificate.py: {ex}")
        db.commit()
        db.refresh(enrollment)

        return {
            "message": "Certificate generated successfully",
            "url": cert_url,
            "credential_id": credential_id,
            "verify_url": verify_url,
        }
    except Exception as e:
        print(f"[CERTIFICATE] Upload/commit failed: {e}")
        db.rollback()
        raise HTTPException(status_code=500, detail="Failed to finalize certificate upload.")
