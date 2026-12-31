import io
import uuid
from datetime import datetime
from typing import Any, Dict, Optional
from uuid import UUID

import fitz  # PyMuPDF
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from pydantic import BaseModel
from sqlalchemy import func
from sqlalchemy.orm import Session, joinedload

import models
from database import get_db
from services import auth
from services.bunny_service import upload_bytes_to_bunny
from services.certificate_renderer import (
    ALL_PLACEHOLDERS,
    STARTER_CUSTOM_HTML,
    build_qr_data_url,
    render_certificate_html,
    render_html_to_pdf_bytes,
    sanitize_certificate_html,
    validate_custom_html,
)

router = APIRouter(prefix="/certificates", tags=["Certificates"])

PORTAL_BASE_URL = "https://learn.nu-age.com.ng"

PRESETS_META = [
    {"id": "classic", "name": "Classic Academic", "desc": "Ivory paper, double border, timeless serif styling"},
    {"id": "modern", "name": "Modern Emerald", "desc": "Bold vertical brand bar, crisp geometric typography"},
    {"id": "executive", "name": "Executive Dark", "desc": "Deep charcoal-emerald canvas with gold hairline frame"},
    {"id": "minimal", "name": "Minimalist Swiss", "desc": "Asymmetric editorial layout with generous whitespace"},
]


class CertificateConfigPayload(BaseModel):
    mode: str = "default"  # default | inherit | preset | custom_html
    preset_id: Optional[str] = "classic"
    primary_color: Optional[str] = None
    accent_color: Optional[str] = "#F59E0B"
    subtitle: Optional[str] = "Certificate of Completion"
    org_logo_url: Optional[str] = None
    background_image_url: Optional[str] = None
    signatory_name: Optional[str] = ""
    signatory_title: Optional[str] = ""
    signature_url: Optional[str] = None
    signatory2_name: Optional[str] = ""
    signatory2_title: Optional[str] = ""
    signature2_url: Optional[str] = None
    linkedin_org_id: Optional[str] = ""
    custom_html: Optional[str] = ""


class CertificatePreviewPayload(BaseModel):
    config: Dict[str, Any]
    org_name: Optional[str] = "Your Organisation"
    org_logo_url: Optional[str] = None
    course_name: Optional[str] = "Applied Machine Learning & Python"
    student_name: Optional[str] = "Adaeze Okafor"
    primary_color: Optional[str] = "#035800"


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


def _require_org_admin(db: Session, org_id: UUID, user: models.User) -> models.Organisation:
    org = db.query(models.Organisation).filter_by(id=org_id).first()
    if not org:
        raise HTTPException(status_code=404, detail="Organisation not found.")
    if str(org.owner_id) == str(user.id):
        return org
    mem = db.query(models.OrganisationMember).filter_by(
        organisation_id=org_id, user_id=user.id
    ).first()
    if mem and str(mem.role or "").lower() in ("admin", "owner"):
        return org
    raise HTTPException(status_code=403, detail="Only organisation admins can manage certificate templates.")


def _require_course_manager(db: Session, course_id: UUID, user: models.User) -> models.Course:
    course = (
        db.query(models.Course)
        .options(joinedload(models.Course.organisation))
        .filter_by(id=course_id)
        .first()
    )
    if not course:
        raise HTTPException(status_code=404, detail="Course not found.")
    if str(course.admin_id) == str(user.id) or (course.teacher_id and str(course.teacher_id) == str(user.id)):
        return course
    if course.org_id:
        org = course.organisation
        if org and str(org.owner_id) == str(user.id):
            return course
        mem = db.query(models.OrganisationMember).filter_by(
            organisation_id=course.org_id, user_id=user.id
        ).first()
        if mem and str(mem.role or "").lower() in ("admin", "owner", "teacher"):
            return course
    raise HTTPException(status_code=403, detail="You do not have permission to edit this course's certificate.")


def _resolve_effective_config(course: models.Course, org: Optional[models.Organisation]) -> Optional[Dict[str, Any]]:
    c_cfg = course.certificate_config if isinstance(course.certificate_config, dict) else None
    o_cfg = org.certificate_config if (org and isinstance(org.certificate_config, dict)) else None

    if c_cfg:
        mode = str(c_cfg.get("mode") or "inherit").lower()
        if mode == "default":
            return None
        if mode in ("preset", "custom_html"):
            return c_cfg
    if o_cfg:
        mode = str(o_cfg.get("mode") or "default").lower()
        if mode in ("preset", "custom_html"):
            return o_cfg
    return None


def _resolve_linkedin_org_id(course: Optional[models.Course], org: Optional[models.Organisation]) -> Optional[str]:
    for cfg in (
        course.certificate_config if (course and isinstance(course.certificate_config, dict)) else None,
        org.certificate_config if (org and isinstance(org.certificate_config, dict)) else None,
    ):
        if cfg and str(cfg.get("linkedin_org_id") or "").strip():
            return str(cfg["linkedin_org_id"]).strip()
    return None


@router.get("/studio/meta")
def get_certificate_studio_meta():
    return {
        "presets": PRESETS_META,
        "placeholders": ALL_PLACEHOLDERS,
        "starter_html": STARTER_CUSTOM_HTML,
    }


@router.get("/org/{org_id}/config")
def get_org_certificate_config(
    org_id: UUID,
    user=Depends(auth.get_current_user),
    db: Session = Depends(get_db),
):
    org = _require_org_admin(db, org_id, user)
    return {
        "config": org.certificate_config or {"mode": "default", "preset_id": "classic"},
        "org_name": org.name,
        "org_logo_url": getattr(org, "logo", None),
        "theme_color": getattr(org, "theme_color", None) or "#035800",
    }


@router.put("/org/{org_id}/config")
def save_org_certificate_config(
    org_id: UUID,
    payload: CertificateConfigPayload,
    user=Depends(auth.get_current_user),
    db: Session = Depends(get_db),
):
    org = _require_org_admin(db, org_id, user)
    data = payload.model_dump()
    if data.get("mode") == "custom_html":
        val = validate_custom_html(data.get("custom_html") or "")
        if not val["valid"]:
            raise HTTPException(
                status_code=400,
                detail=f"Custom HTML is missing required placeholders: {', '.join('{{' + k + '}}' for k in val['missing_required'])}",
            )
        data["custom_html"] = sanitize_certificate_html(data.get("custom_html") or "")
    org.certificate_config = data
    db.commit()
    db.refresh(org)
    return {"message": "Organisation certificate template saved.", "config": org.certificate_config}


@router.get("/course/{course_id}/config")
def get_course_certificate_config(
    course_id: UUID,
    user=Depends(auth.get_current_user),
    db: Session = Depends(get_db),
):
    course = _require_course_manager(db, course_id, user)
    org = course.organisation
    return {
        "config": course.certificate_config or {"mode": "inherit", "preset_id": "classic"},
        "org_config": org.certificate_config if org else None,
        "course_name": course.name,
        "auto_certificate": course.auto_certificate,
        "org_name": org.name if org else "Nu Age",
        "org_logo_url": getattr(org, "logo", None) if org else None,
        "theme_color": (getattr(org, "theme_color", None) if org else None) or "#035800",
    }


@router.put("/course/{course_id}/config")
def save_course_certificate_config(
    course_id: UUID,
    payload: CertificateConfigPayload,
    user=Depends(auth.get_current_user),
    db: Session = Depends(get_db),
):
    course = _require_course_manager(db, course_id, user)
    data = payload.model_dump()
    if data.get("mode") == "custom_html":
        val = validate_custom_html(data.get("custom_html") or "")
        if not val["valid"]:
            raise HTTPException(
                status_code=400,
                detail=f"Custom HTML is missing required placeholders: {', '.join('{{' + k + '}}' for k in val['missing_required'])}",
            )
        data["custom_html"] = sanitize_certificate_html(data.get("custom_html") or "")
    course.certificate_config = data
    db.commit()
    db.refresh(course)
    return {"message": "Course certificate settings saved.", "config": course.certificate_config}


@router.post("/upload-asset")
async def upload_certificate_asset(
    file: UploadFile = File(...),
    kind: str = Form("signature"),
    org_id: Optional[str] = Form(None),
    user=Depends(auth.get_current_user),
):
    """Upload a transparent signature PNG, org logo, or background image to Bunny CDN."""
    filename = (file.filename or "asset.png").lower()
    if not any(filename.endswith(ext) for ext in (".png", ".jpg", ".jpeg", ".webp", ".svg")):
        raise HTTPException(status_code=400, detail="Only PNG, JPG, WebP, or SVG images are supported.")
    raw = await file.read()
    if len(raw) > 6 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="Asset file must be under 6 MB.")
    ext = filename.rsplit(".", 1)[-1]
    clean_kind = kind if kind in ("signature", "background", "logo") else "asset"
    scope = (org_id or str(user.id)).replace("/", "")
    safe_name = f"{clean_kind}_{uuid.uuid4().hex[:10]}.{ext}"
    folder = f"certificates/assets/{scope}"
    url = await upload_bytes_to_bunny(raw, safe_name, folder)
    return {"url": url, "kind": clean_kind}


@router.post("/preview")
def preview_certificate_template(
    payload: CertificatePreviewPayload,
    user=Depends(auth.get_current_user),
):
    sample_id = "NU-PREVIEW1"
    verify_url = _build_verify_url(sample_id)
    ctx = {
        "student_name": payload.student_name or "Adaeze Okafor",
        "course_name": payload.course_name or "Applied Machine Learning & Python",
        "org_name": payload.org_name or "Your Organisation",
        "org_logo_url": payload.org_logo_url or "",
        "completion_date": datetime.now().strftime("%B %d, %Y"),
        "credential_id": sample_id,
        "verify_url": verify_url,
        "qr_code_data_url": build_qr_data_url(verify_url),
        "primary_color": payload.primary_color or "#035800",
    }
    validation = None
    if str(payload.config.get("mode") or "").lower() == "custom_html":
        validation = validate_custom_html(str(payload.config.get("custom_html") or ""))
    rendered_html = render_certificate_html(payload.config, ctx)
    return {"html": rendered_html, "validation": validation}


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
    org_logo_url = (getattr(org, "logo", None) or getattr(org, "logo_url", None)) if org else None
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
        "linkedin_org_id": _resolve_linkedin_org_id(course, org),
        "issued_at": issued_dt.isoformat() if hasattr(issued_dt, "isoformat") else str(issued_dt),
        "issue_year": issued_dt.year if hasattr(issued_dt, "year") else datetime.utcnow().year,
        "issue_month": issued_dt.month if hasattr(issued_dt, "month") else datetime.utcnow().month,
        "certificate_url": enrollment.certificate_url,
        "verify_url": _build_verify_url(enrollment.credential_id),
    }


@router.post("/{course_id}/generate")
async def generate_and_upload_certificate(
    course_id: UUID,
    regenerate: bool = False,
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

    if enrollment.certificate_url and not regenerate:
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
    org_logo = (getattr(org, "logo", None) or getattr(org, "logo_url", None) or "") if org else ""
    student_name = f"{user.first_name or ''} {user.last_name or ''}".strip() or "Nu Age Learner"
    credential_id = enrollment.credential_id or f"NU-{str(uuid.uuid4())[:8].upper()}"
    verify_url = _build_verify_url(credential_id)
    completion_date = datetime.now().strftime("%B %d, %Y")

    effective_cfg = _resolve_effective_config(course, org)

    # 3. Render PDF (Custom/Preset HTML Engine OR Default PyMuPDF Template)
    try:
        if effective_cfg:
            ctx = {
                "student_name": student_name,
                "course_name": course.name,
                "org_name": org_name,
                "org_logo_url": org_logo,
                "completion_date": completion_date,
                "credential_id": credential_id,
                "verify_url": verify_url,
                "qr_code_data_url": build_qr_data_url(verify_url),
                "primary_color": (getattr(org, "theme_color", None) if org else None) or "#035800",
            }
            rendered_html = render_certificate_html(effective_cfg, ctx)
            asset_bytes = render_html_to_pdf_bytes(rendered_html)
        else:
            template_path = "templates/Course_certificate.pdf"
            doc = fitz.open(template_path)
            page = doc[0]

            name_rect = fitz.Rect(0, 235, 842, 310)
            page.insert_textbox(
                name_rect, student_name, fontsize=38, fontname="tiit",
                color=(0.1, 0.1, 0.1), align=fitz.TEXT_ALIGN_CENTER,
            )
            course_rect = fitz.Rect(0, 375, 842, 415)
            page.insert_textbox(
                course_rect, course.name, fontsize=18, fontname="tibo",
                color=(0.01, 0.35, 0.0), align=fitz.TEXT_ALIGN_CENTER,
            )
            org_rect = fitz.Rect(0, 415, 842, 435)
            page.insert_textbox(
                org_rect, f"Offered by {org_name}", fontsize=10, fontname="helv",
                color=(0.53, 0.50, 0.44), align=fitz.TEXT_ALIGN_CENTER,
            )
            date_rect = fitz.Rect(100, 490, 217, 510)
            page.insert_textbox(
                date_rect, completion_date, fontsize=10, fontname="hebo",
                color=(0.26, 0.26, 0.26), align=fitz.TEXT_ALIGN_CENTER,
            )
            id_rect = fitz.Rect(455, 560, 740, 575)
            page.insert_textbox(
                id_rect, f"{credential_id}  |  {verify_url}", fontsize=7.5, fontname="helv",
                color=(0.45, 0.45, 0.45), align=fitz.TEXT_ALIGN_LEFT,
            )
            qr_bytes = _build_qr_png_bytes(verify_url)
            if qr_bytes:
                page.insert_image(fitz.Rect(748, 492, 810, 554), stream=qr_bytes)

            asset_bytes = doc.write()
            doc.close()
    except Exception as e:
        print(f"[CERTIFICATE] Rendering failed: {e}")
        raise HTTPException(status_code=500, detail="Failed to render certificate PDF.")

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
