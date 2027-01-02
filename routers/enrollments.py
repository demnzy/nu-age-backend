from fastapi import APIRouter, Depends, HTTPException, status, Query
from pydantic import BaseModel
from sqlalchemy.orm import Session, joinedload
from sqlalchemy import func, select, and_, delete
from typing import List
from uuid import UUID
import uuid
from schemas import *

# Adjust these imports to match your project structure
import models
from schemas import EnrollmentBase, CourseOut # Keep your existing schemas
from database import get_db
from services import auth

router = APIRouter()

# --- New Schemas for Bulk Actions (Move to schemas.py if desired) ---
class StudentEnrollmentState(BaseModel):
    id: str
    name: str
    email: str
    is_enrolled: bool

class EnrollmentActionPayload(BaseModel):
    student_ids: List[str]

# --- Helper Function ---
def add_to_db(item, db):
    db.add(item)
    db.commit()
    db.refresh(item)
    return item

# ==========================================
# EXISTING ROUTES (Fixed & Optimized)
# ==========================================
  
@router.post('/courses/{id}/enrol')
def enrol(id: UUID, enrollment: EnrollmentBase = None, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    course = db.query(models.Course).filter(models.Course.id == id).first()
    if not course:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Course not found")
        
    # 1. Determine target student and verify permissions
    if not course.public:
        # Private enrollment (Admin adding a specific student)
        if user.id != course.admin_id:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You cannot enrol in this course yet")
            
        target_student_id = enrollment.student_id if enrollment else user.id
    else:
        # Self (public) enrollment
        target_student_id = user.id

    # 2. Check for existing enrollment
    is_enrolled = db.query(models.Enrollment).filter(
        models.Enrollment.course_id == id, 
        models.Enrollment.student_id == target_student_id
    ).first()
    
    if is_enrolled:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Student is already enrolled in this course")
        
    # 3. Create Enrollment Record
    enrol_record = models.Enrollment(student_id=target_student_id, course_id=id)
    db.add(enrol_record)
    db.flush() # Secure the enrollment ID without closing the transaction

    # 4. CHAT INTEGRATION: Auto-add to the course group chat
    if getattr(course, "chat_id", None):
        existing_member = db.query(models.ChannelMember).filter_by(
            channel_id=course.chat_id, user_id=target_student_id
        ).first()

        if not existing_member:
            # Add to the chat room
            db.add(models.ChannelMember(
                channel_id=course.chat_id,
                user_id=target_student_id,
                role="member"
            ))

            # Fetch the user to get their actual name
            target_user_obj = db.query(models.User).filter_by(id=target_student_id).first()
            if target_user_obj:
                # Generate the System Message
                sys_msg = models.Message(
                    channel_id=course.chat_id,
                    sender_id=target_student_id, # Or use a dedicated system UUID if you have one
                    content=f"{target_user_obj.first_name} {target_user_obj.last_name} joined the course!",
                    type="system" 
                )
                db.add(sys_msg)

    # 5. Finalize transaction
    db.commit()
    db.refresh(enrol_record)
    return enrol_record

@router.get('/courses/{course_id}/enrollment')
def get_enrollment(course_id: UUID, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    enrollment = db.query(models.Enrollment).filter(and_(models.Enrollment.course_id == course_id, models.Enrollment.student_id==user.id)).first()
    if not enrollment:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Enrollment does not exist")
    return enrollment    


@router.get('/courses/{id}/enrolled')    
def get_enrolled(id: UUID, db: Session = Depends(get_db)):
    enrolled = db.query(models.Course).filter(models.Course.id == id).first()
    if not enrolled:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Course not found")
        
    enrollments = enrolled.Students
    if not enrollments:
        return {"detail": "No students are enrolled in this course"}
    return enrollments           

def _estimate_lesson_minutes(lesson_type: str, content) -> int:
    t = (lesson_type or "text").lower()
    if t == "video":
        return 5
    if t == "code_lab":
        return 5
    if t == "assessment":
        if isinstance(content, dict) and isinstance(content.get("questions"), list):
            return max(2, min(8, len(content["questions"])))
        return 4
    if t == "cards":
        if isinstance(content, dict) and isinstance(content.get("cards"), list):
            return max(2, min(6, (len(content["cards"]) + 2) // 3))
        return 3
    if t in ("stepper", "steps", "scenario", "sequencer", "cloze"):
        return 3
    # Reading / text: ~200 words per minute
    text_str = ""
    if isinstance(content, str):
        text_str = content
    elif isinstance(content, dict):
        text_str = str(content.get("text") or content.get("body") or content.get("markdown") or "")
    words = len(text_str.split())
    if words <= 0:
        return 3
    return max(2, min(10, round(words / 190)))


@router.get('/courses/enrolled', response_model=List[CourseOut])
def get_enrolled_student(id: UUID = Query(None), user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    target_user_id = id if id else user.id
    
    enrollments = db.query(models.Enrollment).filter(
        models.Enrollment.student_id == target_user_id
    ).options(
        joinedload(models.Enrollment.course).joinedload(models.Course.admin),
        joinedload(models.Enrollment.course).joinedload(models.Course.category)
    ).all()

    if not enrollments:
        return []

    course_ids = [e.course_id for e in enrollments if e.course is not None]

    # Batch-load ordered lessons & completed lesson IDs across all enrolled courses (zero N+1)
    lessons_by_course: dict[UUID, list[models.Lesson]] = {}
    completed_by_course: dict[UUID, set[UUID]] = {}

    if course_ids:
        lesson_rows = (
            db.query(models.Module.course_id, models.Lesson)
            .join(models.Lesson, models.Lesson.module_id == models.Module.id)
            .filter(models.Module.course_id.in_(course_ids))
            .order_by(
                models.Module.course_id,
                models.Module.order_index.asc(),
                models.Lesson.order_index.asc(),
            )
            .all()
        )
        for c_id, les in lesson_rows:
            lessons_by_course.setdefault(c_id, []).append(les)

        done_rows = (
            db.query(models.LessonProgress.course_id, models.LessonProgress.lesson_id)
            .filter(
                models.LessonProgress.student_id == target_user_id,
                models.LessonProgress.course_id.in_(course_ids),
            )
            .all()
        )
        for c_id, l_id in done_rows:
            completed_by_course.setdefault(c_id, set()).add(l_id)

    enrolled_courses = []
    for enrollment in enrollments:
        course_obj = enrollment.course
        if not course_obj:
            continue
        c_lessons = lessons_by_course.get(course_obj.id, [])
        done_ids = completed_by_course.get(course_obj.id, set())

        total_l = len(c_lessons)
        done_l = sum(1 for l in c_lessons if l.id in done_ids)
        next_l = next((l for l in c_lessons if l.id not in done_ids), None)

        course_obj.progress = (
            round((done_l / total_l) * 100.0, 1)
            if total_l > 0 and (enrollment.progress is None or done_l > 0)
            else (enrollment.progress or 0.0)
        )
        course_obj.total_lessons = total_l
        course_obj.completed_lessons = done_l
        course_obj.next_lesson_id = str(next_l.id) if next_l else None
        course_obj.next_lesson_title = next_l.title if next_l else None
        course_obj.next_lesson_type = next_l.type if next_l else None
        course_obj.next_lesson_minutes = (
            _estimate_lesson_minutes(next_l.type, next_l.content) if next_l else None
        )
        enrolled_courses.append(course_obj)

    return enrolled_courses       
                  
@router.delete('/courses/{id}/unenroll')
def unenroll(id: UUID, student_id: UUID = Query(None), user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    course = db.query(models.Course).filter(models.Course.id == id).first()
    if not course:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Course not found")

    target_student = student_id if student_id else user.id
    
    # If trying to unenroll someone else, verify admin rights
    if student_id and student_id != user.id:
        if user.id != course.admin_id:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You do not have permission to perform this action")
            
    enrolled = db.query(models.Enrollment).filter(
        models.Enrollment.course_id == id,
        models.Enrollment.student_id == target_student
    ).first()
    
    if not enrolled:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Enrollment record not found")
        
    db.delete(enrolled)
    db.commit()
    return {"detail": "Successfully unenrolled"}

# ==========================================
# NEW BULK ROUTES FOR FLET UI
# ==========================================

@router.get("/courses/{course_id}/enrollments/org-students", response_model=List[StudentEnrollmentState])

@router.get("/{course_id}/enrollments/org-students", response_model=List[StudentEnrollmentState])
def get_org_students_for_course(course_id: UUID, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """Fetches all org members with the 'student' role and flags if they are enrolled in this specific course."""
    course = db.query(models.Course).filter(models.Course.id == course_id).first()
    if not course:
        raise HTTPException(status_code=404, detail="Course not found")
        
    # FIX: Correctly check if user is either the admin OR the teacher
    if user.id not in [course.admin_id, course.teacher_id]:
        raise HTTPException(status_code=403, detail="Not authorized to view course enrollments")

    query = (
        select(
            models.User.id,
            models.User.first_name,
            models.User.last_name,
            models.User.email,
            models.Enrollment.student_id.isnot(None).label("is_enrolled")
        )
        .join(models.OrganisationMember, models.OrganisationMember.user_id == models.User.id)
        .outerjoin(
            models.Enrollment, 
            and_(models.User.id == models.Enrollment.student_id, models.Enrollment.course_id == course_id)
        )
        .where(
            and_(
                models.OrganisationMember.organisation_id == course.org_id,
                # Explicitly filter by the student role within this organization
                models.OrganisationMember.role == "student" 
            )
        )
    )
    
    results = db.execute(query).all()
    
    return [
        {
            "id": str(r.id),
            "name": f"{r.first_name} {r.last_name}",
            "email": r.email,
            "is_enrolled": r.is_enrolled
        }
        for r in results
    ]

@router.post("/courses/{course_id}/enrollments/bulk-enroll")

@router.post("/{course_id}/bulk-enroll") # (Adjust route decorator to match yours)
def bulk_enroll_students(course_id: UUID, payload: EnrollmentActionPayload, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """Bulk enrolls multiple students from the Flet UI and adds them to the course chat."""
    course = db.query(models.Course).filter(models.Course.id == course_id).first()
    
    # 1. Permission Check
    if not course or user.id not in [course.admin_id, course.teacher_id]:
        raise HTTPException(status_code=403, detail="Not authorized to bulk enroll students")

    if not payload.student_ids:
        return {"message": "No students provided."}
        
    enrolled_count = 0
    added_names = []
    c_uuid = uuid.UUID(str(course_id))
    parsed_student_uuids = [uuid.UUID(str(s_id)) for s_id in payload.student_ids]

    # 2. Batch check for existing enrollments (1 query instead of N)
    existing_enrolled_ids = {
        row[0] for row in db.query(models.Enrollment.student_id)
        .filter(models.Enrollment.course_id == c_uuid, models.Enrollment.student_id.in_(parsed_student_uuids))
        .all()
    }
    to_enroll_uuids = [s for s in parsed_student_uuids if s not in existing_enrolled_ids]

    for s_uuid in to_enroll_uuids:
        db.add(models.Enrollment(student_id=s_uuid, course_id=c_uuid))
        enrolled_count += 1

    # 3. CHAT INTEGRATION: Auto-add to group chat in batch (2 queries instead of 2*N)
    if getattr(course, "chat_id", None) and to_enroll_uuids:
        chat_uuid = uuid.UUID(str(course.chat_id))
        existing_chat_member_ids = {
            row[0] for row in db.query(models.ChannelMember.user_id)
            .filter(models.ChannelMember.channel_id == chat_uuid, models.ChannelMember.user_id.in_(to_enroll_uuids))
            .all()
        }
        new_chat_uuids = [s for s in to_enroll_uuids if s not in existing_chat_member_ids]

        if new_chat_uuids:
            for s_uuid in new_chat_uuids:
                db.add(models.ChannelMember(
                    channel_id=chat_uuid,
                    user_id=s_uuid,
                    role="member"
                ))

            # Fetch user names for the summary system message in 1 query
            users = db.query(models.User).filter(models.User.id.in_(new_chat_uuids)).all()
            for u in users:
                added_names.append(f"{u.first_name} {u.last_name}")

    # 4. Create ONE aggregated System Message to prevent spamming the chat
    if added_names and getattr(course, "chat_id", None):
        chat_uuid = uuid.UUID(str(course.chat_id))
        names_string = ", ".join(added_names)
        sys_content = f"{user.first_name} added {names_string} to the course!"
        
        sys_msg = models.Message(
            channel_id=chat_uuid,
            sender_id=uuid.UUID(str(user.id)), # Cast the user ID here too!
            content=sys_content,
            type="system"
        )
        db.add(sys_msg)

    # 5. Finalize transaction
    db.commit()
    return {"success": True, "message": f"Successfully enrolled {enrolled_count} students."}

@router.post("/courses/{course_id}/enrollments/bulk-unenroll")
def bulk_unenroll_students(course_id: UUID, payload: EnrollmentActionPayload, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """Bulk unenrolls multiple students from the Flet UI."""
    course = db.query(models.Course).filter(models.Course.id == course_id).first()
    if not course or user.id != (course.admin_id or course.teacher_id):
        raise HTTPException(status_code=403, detail="Not authorized")

    if not payload.student_ids:
        return {"message": "No students provided."}
        
    stmt = delete(models.Enrollment).where(
        and_(
            models.Enrollment.course_id == course_id,
            models.Enrollment.student_id.in_(payload.student_ids)
        )
    )
    db.execute(stmt)
    db.commit()
    return {"success": True, "message": f"Unenrolled {len(payload.student_ids)} students."}

def format_seconds(seconds: int) -> str:
    """Helper to convert seconds into a readable string like '12h 34m'"""
    hours, remainder = divmod(seconds, 3600)
    minutes, _ = divmod(remainder, 60)
    if hours > 0:
        return f"{int(hours)}h {int(minutes)}m"
    return f"{int(minutes)}m"

@router.get("/enrollments/{course_id}/stats", response_model=EnrollmentStatsResponse)
def get_enrollment_stats(
    course_id: UUID, 
    db: Session = Depends(get_db), 
    current_user = Depends(auth.get_current_user)
):
    # 1. Fetch the user's specific enrollment
    enrollment = db.query(models.Enrollment).filter(
        models.Enrollment.course_id == course_id,
        models.Enrollment.student_id == current_user.id
    ).first()

    if not enrollment:
        raise HTTPException(status_code=404, detail="Enrollment not found.")
        
    if not enrollment.completed_at:
        raise HTTPException(status_code=400, detail="Cannot fetch stats for a course that is not 100% complete.")

    # 2. Calculate their personal time spent
    time_spent_td = enrollment.completed_at - enrollment.enrolled_at
    user_time_seconds = int(time_spent_td.total_seconds())

    # 3. LEADERBOARD MATH: Get all completed enrollments for THIS specific course
    # We filter for enrollments that have a completed_at date
    peer_enrollments = db.query(models.Enrollment).filter(
        models.Enrollment.course_id == enrollment.course_id,
        models.Enrollment.completed_at.isnot(None)
    ).all()

    # Calculate completion times for everyone
    # (In a massive app with millions of rows, you'd do this purely in Postgres via EXTRACT EPOCH, 
    # but doing it in Python is perfectly fine and highly performant for standard usage)
    completion_times = []
    for peer in peer_enrollments:
        delta = peer.completed_at - peer.enrolled_at
        completion_times.append(int(delta.total_seconds()))

    # Sort times from fastest (lowest seconds) to slowest (highest seconds)
    completion_times.sort()
    course = db.query(models.Course).filter(models.Course.id==course_id).first()
    course_name = course.name
    total_completers = len(completion_times)
    
    # 4. Calculate User's Rank and Percentile
    # .index() finds the first occurrence, which acts as their rank (0-indexed, so we add 1)
    rank = completion_times.index(user_time_seconds) + 1 
    
    # Percentile: (Number of people slower than you / Total people) * 100
    people_slower = total_completers - rank
    percentile = (people_slower / total_completers) * 100 if total_completers > 1 else 0.0

    # 5. Construct the dynamic Certificate URL
    # Assuming you have a certificate router like `/certificates/download/{enrollment_id}`
    cert_url = enrollment.certificate_url

    return {
        "course_id": enrollment.course_id,
        "course_title": course_name,
        "enrolled_at": enrollment.enrolled_at,
        "completed_at": enrollment.completed_at,
        "time_spent_seconds": user_time_seconds,
        "time_spent_formatted": format_seconds(user_time_seconds),
        "certificate_download_url": cert_url,
        "auto_certificate": course.auto_certificate,
        "leaderboard_rank": rank,
        "total_completers": total_completers,
        "faster_than_percentile": round(percentile, 1)
    }