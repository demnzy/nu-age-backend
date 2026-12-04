from typing import List, Dict, Any
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session,joinedload
from pydantic import BaseModel
from sqlalchemy import func, or_
from uuid import UUID
import models
from database import get_db
from services import auth
from uuid import UUID
# Adjusted the prefix so it naturally matches the /courses/... path from your logs
router = APIRouter(prefix="/courses", tags=["Curriculum"])

# ==========================================
# PYDANTIC SCHEMAS
# ==========================================

class BulkLessonCreate(BaseModel):
    title: str
    type: str
    order_index: int
    content: Dict[str, Any] # Accepts ANY valid dictionary for JSONB

class BulkModuleCreate(BaseModel):
    title: str
    order_index: int
    lessons: List[BulkLessonCreate] = []

class BulkCurriculumPayload(BaseModel):
    modules: List[BulkModuleCreate]



# 1. Lesson Schema (matches your JSONB content)
class LessonRead(BaseModel):
    id: UUID
    title: str
    type: str
    order_index: int
    content: Dict[str, Any]
    is_completed: bool # <-- New field
    

    class Config:
        from_attributes = True

# 2. Module Schema (contains a list of LessonRead)
class ModuleRead(BaseModel):
    id: UUID
    title: str
    order_index: int
    lessons: List[LessonRead] = []

    class Config:
        from_attributes = True

# 3. The Final Nested Wrapper
class CourseCurriculumRead(BaseModel):
    course_id: UUID
    course_title:str
    auto_certificate: bool
    modules: List[ModuleRead]
    completed_lesson_ids: List[str] # <-- New field
# ==========================================
# THE BULK PUBLISH ENDPOINT
# ==========================================

@router.post('/{course_id}/curriculum/bulk')
async def save_bulk_curriculum(
    course_id: str,
    payload: BulkCurriculumPayload,
    user = Depends(auth.get_current_user),
    db: Session = Depends(get_db)
):
    """
    Takes a deeply nested JSON dictionary and saves the entire curriculum.
    Uses 'Wipe & Replace' with a transaction rollback for total safety.
    """
    # 1. Verify Course exists
    course = db.query(models.Course).filter(models.Course.id == course_id).first()
    if not course:
        raise HTTPException(status_code=404, detail="Course not found")

    # (Optional: Add a check here to ensure `user.id` owns/manages this course)

    try:
        # 2. WIPE & REPLACE STRATEGY
        # Delete existing modules for this course. 
        # (Postgres CASCADE will automatically delete the attached lessons).
        db.query(models.Module).filter(models.Module.course_id == course_id).delete(synchronize_session=False)
        db.flush() 

        created_modules_count = 0
        created_lessons_count = 0

        # 3. Iterate through the new Modules
        for mod_data in payload.modules:
            new_module = models.Module(
                title=mod_data.title,
                order_index=mod_data.order_index,
                course_id=course_id
            )
            db.add(new_module)
            
            # Flush to generate the new module's UUID instantly
            db.flush() 
            created_modules_count += 1

            # 4. Iterate through the Lessons inside this Module
            for les_data in mod_data.lessons:
                new_lesson = models.Lesson(
                    title=les_data.title,
                    type=les_data.type,
                    order_index=les_data.order_index,
                    content=les_data.content, 
                    module_id=new_module.id # Inject the freshly flushed Module ID
                )
                db.add(new_lesson)
                created_lessons_count += 1

        # 5. THE FINAL COMMIT
        # Lock it all in permanently.
        db.commit()

        return {
            "message": "Curriculum published successfully!", 
            "stats": {
                "modules_created": created_modules_count,
                "lessons_created": created_lessons_count
            }
        }

    except Exception as e:
        # If anything fails (bad data, DB crash), rollback the whole transaction.
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, 
            detail=f"Curriculum save failed: {str(e)}"
        )

@router.get('/{course_id}/curriculum', response_model=CourseCurriculumRead)
async def get_course_curriculum(
    course_id: str,
    db: Session = Depends(get_db),
    user = Depends(auth.get_current_user)
):
    # 1. Fetch the course first to guarantee we have the title and handle 404s
    course = db.query(models.Course).filter(models.Course.id == course_id).first()
    if not course:
        raise HTTPException(status_code=404, detail="Course not found")

    # 2. Fetch overall progress from the Enrollment ledger
    enrollment = db.query(models.Enrollment).filter_by(course_id=course_id, student_id=user.id).first()
    overall_progress = enrollment.progress if enrollment else 0.0

    # 3. Fetch all lesson IDs this specific student has completed
    completed_lesson_records = db.query(models.LessonProgress.lesson_id).filter_by(
        course_id=course_id, student_id=user.id
    ).all()
    completed_lesson_ids = [str(record[0]) for record in completed_lesson_records]

    # 4. Fetch modules and EAGERLY load their lessons (Your N+1 optimization)
    modules = db.query(models.Module).filter(
        models.Module.course_id == course_id
    ).options(
        joinedload(models.Module.lessons)
    ).order_by(models.Module.order_index.asc()).all()

    # 5. Assemble the response payload
    modules_list = []
    total_curriculum_lessons = 0
    matched_completed_lessons = 0
    completed_set = set(completed_lesson_ids)
    for mod in modules:
        # Sort the lessons inside each module
        mod.lessons.sort(key=lambda x: x.order_index)
        
        lessons_list = []
        for lesson in mod.lessons:
            total_curriculum_lessons += 1
            is_comp = str(lesson.id) in completed_set
            if is_comp:
                matched_completed_lessons += 1
            lessons_list.append({
                "id": str(lesson.id),
                "title": lesson.title,
                "type": lesson.type,
                "order_index": lesson.order_index,
                "content": lesson.content,
                # Dynamically calculate if this specific user finished this lesson
                "is_completed": is_comp
            })
            
        modules_list.append({
            "id": str(mod.id),
            "title": mod.title,
            "order_index": mod.order_index,
            "lessons": lessons_list
        })

    # Self-heal enrollment.progress if curriculum edits or prior rollbacks left it out of sync
    if enrollment is not None and total_curriculum_lessons > 0:
        computed_pct = min(100.0, round((matched_completed_lessons / total_curriculum_lessons) * 100.0, 2))
        if matched_completed_lessons >= total_curriculum_lessons or computed_pct >= 99.0:
            computed_pct = 100.0
        if enrollment.completed_at is None and abs((enrollment.progress or 0.0) - computed_pct) >= 0.5:
            enrollment.progress = computed_pct
            if computed_pct >= 100.0:
                enrollment.completed_at = func.now()
            db.commit()
            overall_progress = computed_pct

    return {
        "course_id": course_id,
        "course_title": course.name,
        "auto_certificate": course.auto_certificate,
        "overall_progress": overall_progress,
        "completed_lesson_ids": completed_lesson_ids,
        "modules": modules_list
    }

@router.post("/{course_id}/lessons/{lesson_id}/complete")
def mark_lesson_complete(
    course_id: UUID, 
    lesson_id: UUID, 
    user=Depends(auth.get_current_user), 
    db: Session=Depends(get_db)
):
    """Marks a lesson as complete and updates overall course progress."""
    
    # 1. Verify Enrollment (or auto-provision for authorized course staff / space / cohort members)
    enrollment = db.query(models.Enrollment).filter_by(
        course_id=course_id, student_id=user.id
    ).first()
    
    if not enrollment:
        course = db.query(models.Course).filter_by(id=course_id).first()
        if not course:
            raise HTTPException(status_code=404, detail="Course not found.")

        is_authorized_member = (
            course.admin_id == user.id
            or course.teacher_id == user.id
            or (
                course.org_id is not None
                and db.query(models.OrganisationMember).filter_by(
                    organisation_id=course.org_id, user_id=user.id
                ).first() is not None
            )
            or (
                db.query(models.CourseSpaceMember.id)
                .join(models.CourseSpaceCourse, models.CourseSpaceCourse.space_id == models.CourseSpaceMember.space_id)
                .filter(
                    models.CourseSpaceMember.user_id == user.id,
                    models.CourseSpaceCourse.course_id == course_id,
                )
                .first() is not None
            )
            or (
                db.query(models.CohortMember.id)
                .join(models.CohortCourse, models.CohortCourse.cohort_id == models.CohortMember.cohort_id)
                .filter(
                    models.CohortMember.user_id == user.id,
                    models.CohortCourse.course_id == course_id,
                )
                .first() is not None
            )
        )
        if not is_authorized_member:
            raise HTTPException(status_code=403, detail="You are not enrolled in this course.")

        enrollment = models.Enrollment(student_id=user.id, course_id=course_id, progress=0.0)
        db.add(enrollment)
        db.flush()

    # 2. Check if already marked complete (Idempotency)
    existing_progress = db.query(models.LessonProgress).filter_by(
        student_id=user.id, lesson_id=lesson_id
    ).first()
    
    newly_completed_lesson = False
    if not existing_progress:
        # Verify lesson exists in lessons table to prevent foreign key violation if lesson was deleted
        lesson = db.query(models.Lesson).filter_by(id=lesson_id).first()
        if not lesson:
            return {"message": "Lesson does not exist or was removed", "status": "skipped"}

        # Create the progress record
        new_progress = models.LessonProgress(
            student_id=user.id, 
            lesson_id=lesson_id, 
            course_id=course_id
        )
        db.add(new_progress)
        db.flush() # Flush to get it into the transaction before calculating totals
        newly_completed_lesson = True

    # 3. Recalculate Overall Course Progress
    total_lessons = (
        db.query(func.count(models.Lesson.id))
        .join(models.Module, models.Lesson.module_id == models.Module.id)
        .filter(models.Module.course_id == course_id)
        .scalar()
    ) or 0

    completed_lessons = db.query(func.count(func.distinct(models.LessonProgress.lesson_id))).filter_by(
        course_id=course_id, student_id=user.id
    ).scalar() or 0

    just_finished_course = False
    if total_lessons > 0:
        new_percentage = min(100.0, round((completed_lessons / total_lessons) * 100.0, 2))
        if completed_lessons >= total_lessons or new_percentage >= 99.0:
            was_already_completed = (enrollment.progress or 0) >= 100.0 or enrollment.completed_at is not None
            enrollment.progress = 100.0
            if enrollment.completed_at is None:
                enrollment.completed_at = func.now()
            if not was_already_completed:
                just_finished_course = True
        else:
            enrollment.progress = new_percentage
        db.flush()
        
        # 4. Update Playlist Progress inside a SAVEPOINT so playlist rollup can never abort course progress
        try:
            with db.begin_nested():
                playlists_enrolled = db.query(models.PlaylistEnrollment).join(
                    models.PlaylistCourse,
                    models.PlaylistCourse.playlist_id == models.PlaylistEnrollment.playlist_id,
                ).filter(
                    models.PlaylistEnrollment.student_id == user.id,
                    models.PlaylistCourse.course_id == course_id,
                ).all()

                for pe in playlists_enrolled:
                    p_course_ids = [
                        r[0] for r in db.query(models.PlaylistCourse.course_id)
                        .filter(models.PlaylistCourse.playlist_id == pe.playlist_id)
                        .all()
                    ]
                    total_c = len(p_course_ids)
                    if total_c > 0:
                        enr_rows = db.query(
                            models.Enrollment.progress,
                            models.Enrollment.completed_at,
                        ).filter(
                            models.Enrollment.student_id == user.id,
                            models.Enrollment.course_id.in_(p_course_ids),
                        ).all()
                        completed_c = sum(
                            1 for prog, comp_at in enr_rows
                            if (prog or 0.0) >= 99.9 or comp_at is not None
                        )
                        avg_prog = round(
                            sum(min(100.0, float(prog or 0.0)) for prog, _ in enr_rows) / total_c,
                            1,
                        )
                        if completed_c >= total_c:
                            pe.progress = 100.0
                            if not pe.completed_at:
                                pe.completed_at = func.now()
                        else:
                            pe.progress = avg_prog
        except Exception as pe_err:
            print(f"[CURRICULUM] Warning updating playlist progress for {course_id}: {pe_err}")

    # Commit core lesson + enrollment + playlist progress FIRST before non-critical gamification hooks
    db.commit()
    final_progress = enrollment.progress

    # 5. Post-commit gamification hooks (daily streak, duo partnership minutes, course completion objective)
    try:
        from services.streak_service import sync_user_daily_streak
        sync_user_daily_streak(db, user, commit=True)
    except Exception as st_err:
        print(f"[STREAK] Notice syncing streak on lesson complete: {st_err}")

    if just_finished_course:
        try:
            from services import coin_service
            coin_service.record_metric_event(db, user.id, "finish_course", 1)
        except Exception as ex:
            print(f"[OBJECTIVES] Error tracking course completion: {ex}")

    if newly_completed_lesson:
        try:
            from routers.study_partners import _record_partner_study_activity
            active_p = db.query(models.StudyPartnership).filter(
                models.StudyPartnership.status == "active",
                or_(
                    models.StudyPartnership.user_a_id == user.id,
                    models.StudyPartnership.user_b_id == user.id,
                ),
            ).first()
            if active_p:
                _record_partner_study_activity(db, active_p, user.id, minutes=5, questions=0)
                db.commit()
        except Exception as duo_err:
            db.rollback()
            print(f"[DUO] Notice updating partner activity on lesson complete: {duo_err}")

    return {
        "message": "Lesson completed", 
        "course_progress": final_progress
    }