from datetime import datetime, timezone
import random
from database import Base
import uuid
from sqlalchemy.dialects.postgresql import UUID, JSONB
from sqlalchemy import Enum as SQLEnum
from sqlalchemy import Column, Integer, BigInteger, String, DateTime, ForeignKey, Enum, Boolean, Float, ForeignKeyConstraint, UniqueConstraint, Date, Index, Text, JSON
from sqlalchemy.sql import func
from sqlalchemy.orm import relationship, backref
from schemas import Roles, Gender
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.sql import false
#entities
import enum

# 1. Define the types of chats Nu-Age will support
class ChannelType(str, enum.Enum):
    COURSE = "course"             # Auto-created for a course cohort
    ORGANISATION = "organisation" # Org-wide general chat
    CUSTOM = "custom"             # Created by a teacher/admin (e.g., "Study Group A")
    DIRECT = "direct"             # 1-on-1 DM between users


class User(Base):
    __tablename__ = 'user'
    id = Column(UUID(as_uuid=True), primary_key = True, default=uuid.uuid4, index=True)
    first_name = Column(String, nullable=False )
    last_name = Column(String, nullable=False )
    gender = Column(Enum(Gender), nullable=False)
    email = Column(String, unique= True )
    password = Column(String, nullable= False)
    username = Column(String, nullable= False, unique= True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    number = Column(String, nullable= True)
    role = Column(Enum(Roles), nullable=False)
    university = Column(String, nullable=True)
    streak = Column(Integer, default=0, nullable=True)
    streak_freezes = Column(Integer, default=0, nullable=False, server_default="0")
    last_streak_freeze_date = Column(Date, nullable=True)
    email_nudges_mode = Column(String(30), default="all", nullable=False, server_default="all")  # 'all' | 'essential_only'
    last_reengagement_email_at = Column(DateTime(timezone=True), nullable=True)
    last_monthly_recap_period = Column(String(16), nullable=True)  # e.g. '2026-12'
    coins_balance = Column(Integer, default=0, nullable=True)
    last_login_date = Column(Date, nullable=True)
    is_verified = Column(Boolean, default=False)
    profile_picture_url = Column(String, nullable=True)
     
    organisations = relationship("Organisation", secondary="OrganisationMembers", back_populates="members")
    courses= relationship("Course", secondary= "enrollments", back_populates="Students")
    created_courses = relationship("Course", back_populates="admin", foreign_keys="[Course.admin_id]", cascade="all, delete-orphan", passive_deletes=True)
    teaches = relationship("Course", back_populates="teacher", foreign_keys="[Course.teacher_id]")
    device_tokens = relationship("DeviceToken", backref="user", cascade="all, delete")
class DeviceToken(Base):
    __tablename__ = "device_tokens"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(UUID(as_uuid=True), ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True)
    token = Column(String, unique=True, index=True, nullable=False)
    device_type = Column(String) # e.g., 'android', 'ios', 'desktop'
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))


class SignupOTP(Base):
    __tablename__ = "signup_otps"
    email = Column(String, nullable=False, unique=True, primary_key=True)
    code = Column(String, nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

class PasswordResetOTP(Base):
    __tablename__ = "password_reset_otps"
    email = Column(String, nullable=False, unique=True, primary_key=True)
    code = Column(String, nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

class Organisation(Base):
    __tablename__ = "Organisations"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    name = Column(String, nullable=False, unique=True)
    email = Column(String, unique=True, nullable=False)
    number = Column(String, nullable=False)
    website = Column(String, nullable=True)
    address = Column(String, nullable=False)
    owner_id = Column(UUID(as_uuid=True), ForeignKey("user.id", ondelete="CASCADE"), index=True)
    logo = Column(String, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    plan_id = Column(UUID(as_uuid=True), ForeignKey("plans.id", ondelete="SET NULL"), default="e8b15d94-8a43-4f11-9238-a5c2d6e7f8b9",nullable=True)
    plan_expires_at = Column(DateTime(timezone=True), nullable=True) # Null for lifetime/free plans
    theme_color = Column(String, nullable=True)
    certificate_config = Column(JSONB, nullable=True)
    # Relationships
    members = relationship("User", secondary="OrganisationMembers", back_populates="organisations")
    owner = relationship("User", foreign_keys=[owner_id], backref="owns")
    plan = relationship("Plan", back_populates="organisations", lazy="joined")
    courses = relationship("Course", back_populates="organisation")
    cohorts = relationship("Cohort", back_populates="organisation", cascade="all, delete-orphan")
    
class Plan(Base):
    __tablename__ = "plans"
    
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    name = Column(String, nullable=False, unique=True) # e.g., "Free", "Pro", "Enterprise"
    description = Column(String, nullable=True)
    price = Column(Float, nullable=False, default=0.0)
    
    max_members = Column(Integer, nullable=True)
    max_courses = Column(Integer, nullable=True)
    features = Column(ARRAY(String), nullable=True) 
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    organisations = relationship("Organisation", back_populates="plan")
    
class OrganisationMember(Base):
    __tablename__ = "OrganisationMembers"
    user_id = Column(UUID(as_uuid=True), ForeignKey(User.id, ondelete="CASCADE"), primary_key=True)
    organisation_id = Column(UUID(as_uuid=True), ForeignKey("Organisations.id", ondelete="CASCADE"), primary_key=True, index=True)
    role  = Column(String, nullable=False, default="student")

    __table_args__ = (
        Index("ix_org_members_org_role", "organisation_id", "role"),
    )

class Invitations(Base):
    __tablename__ = "invitations"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    target_email = Column(String, nullable=True)
    organisation_id = Column(UUID(as_uuid=True), ForeignKey("Organisations.id", ondelete="CASCADE"), nullable=False, index=True)
    uses_left = Column(Integer, default=1, nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    created_by = Column(UUID(as_uuid=True), ForeignKey("user.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    role = Column(String,nullable=False, server_default = "student")

    __table_args__ = (
        Index("ix_invitations_org_email", "organisation_id", "target_email"),
        Index("ix_invitations_org_expires", "organisation_id", "expires_at"),
    )
#courses and categories

class Category(Base):
    __tablename__ = "categories"
    id = Column(UUID(as_uuid=True), primary_key = True, default=uuid.uuid4, index=True)
    name= Column(String, nullable=False, unique=True)
    description = Column(String, nullable=False)
    
    courses = relationship("Course", primaryjoin="Category.id==foreign(Course.category_id)", back_populates="category")

class Course(Base):
    __tablename__ = "courses"
    id = Column(UUID(as_uuid=True), primary_key = True, default=uuid.uuid4, index=True)
    admin_id = Column(UUID(as_uuid=True), ForeignKey(User.id, ondelete="CASCADE"), nullable=False, index=True)
    name = Column(String, nullable=False, unique=True)
    description = Column(String, nullable=False, default=name)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    category_id = Column(UUID(as_uuid=True), ForeignKey(Category.id), index=True)
    objectives = Column(ARRAY(String), nullable=True)
    public = Column(String, default="false")
    org_id = Column(UUID(as_uuid=True), ForeignKey(Organisation.id, ondelete = "CASCADE"), nullable = True, index=True)
    image_url= Column(String, nullable=True)
    teacher_id = Column(UUID(as_uuid=True), ForeignKey(User.id, ondelete="SET NULL"), nullable=True, index=True)
    supervised = Column(Boolean, default=False)
    chat_id = Column(UUID(as_uuid=True), ForeignKey("channels.id", ondelete="SET NULL", use_alter=True,), nullable=True)
    is_freelance = Column(Boolean, nullable=False, server_default=false())
    auto_certificate = Column(Boolean, nullable=False, server_default="true")
    certificate_config = Column(JSONB, nullable=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
    rating = Column(Float, default=lambda: random.uniform(4.5, 5.0))
    rating_count = Column(Integer, default=1, server_default="1")
    
    category = relationship("Category", back_populates= "courses", lazy="joined")
    modules = relationship("Module", back_populates="course", order_by="Module.order_index")
    Students = relationship("User", secondary= "enrollments", back_populates="courses")
    admin = relationship("User", foreign_keys=[admin_id], back_populates="created_courses", lazy="joined", passive_deletes=True)
    organisation = relationship("Organisation", back_populates="courses")
    teacher = relationship("User", foreign_keys=[teacher_id], back_populates="teaches")

    @property
    def total_modules(self) -> int:
        if hasattr(self, "_total_modules") and self._total_modules is not None:
            return self._total_modules
        try:
            return len(self.modules) if self.modules else 0
        except Exception:
            return 0

    @total_modules.setter
    def total_modules(self, value: int):
        self._total_modules = value
     
class Enrollment(Base):
    __tablename__ = 'enrollments'
    student_id = Column(UUID(as_uuid=True),ForeignKey(User.id, ondelete = "CASCADE"), primary_key=True)
    course_id = Column(UUID(as_uuid=True), ForeignKey(Course.id, ondelete= "CASCADE"), nullable=False, primary_key=True, index=True)
    final_score= Column(Integer, default=0)
    certificate_url = Column(String, nullable=True)
    credential_id = Column(String, nullable=True)
    enrolled_at  = Column(DateTime(timezone=True), server_default=func.now())
    progress = Column(Float, nullable=False, server_default="0.0", default=0.0)
    completed_at = Column(DateTime(timezone=True), nullable=True)
    user_rating = Column(Float, nullable=True)
    course = relationship("Course",overlaps="Students,courses")
    student = relationship("User",overlaps="Students,courses")

    __table_args__ = (
        Index("ix_enrollments_course_completed", "course_id", "completed_at"),
    )
    
#lessons and Modules
class Module(Base):
    __tablename__ = 'modules'
    id = Column(UUID(as_uuid=True), primary_key = True, default=uuid.uuid4, index=True)
    title = Column(String, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    course_id = Column(UUID(as_uuid=True), ForeignKey(Course.id, ondelete = "CASCADE"), nullable = False, index=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    
    # UPDATE 1: Changed from String to Integer for proper sorting
    order_index = Column(Integer, nullable = False, default=0) 
    
    course = relationship("Course", back_populates="modules")
    lessons = relationship("Lesson", back_populates='modules', order_by="Lesson.order_index")
    
class Lesson(Base):
    __tablename__ = 'lessons'
    id = Column(UUID(as_uuid=True), primary_key = True, default=uuid.uuid4, index=True)
    title = Column(String, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    module_id = Column(UUID(as_uuid=True), ForeignKey(Module.id, ondelete = "CASCADE"), nullable = False, index=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
    
    order_index = Column(Integer, nullable = False)
    
    type = Column(String, nullable=False, default='text')
    
    content = Column(JSONB, nullable=True)
    
    
    modules = relationship("Module", back_populates="lessons")


class LessonProgress(Base):
    __tablename__ = 'lesson_progress'
    
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    
    # Notice we removed the individual ForeignKeys from these two columns
    student_id = Column(UUID(as_uuid=True), nullable=False)
    course_id = Column(UUID(as_uuid=True), nullable=False)
    
    # Lesson link stays the same
    lesson_id = Column(UUID(as_uuid=True), ForeignKey('lessons.id', ondelete="CASCADE"), nullable=False)
    
    completed_at = Column(DateTime(timezone=True), server_default=func.now())
    
    # THE MAGIC HAPPENS HERE: 
    # This explicitly links student_id and course_id to the Enrollment table
    __table_args__ = (
        ForeignKeyConstraint(
            ['student_id', 'course_id'], 
            ['enrollments.student_id', 'enrollments.course_id'], 
            ondelete="CASCADE" # If the enrollment is deleted, this progress is deleted!
        ),
    )


class LessonAudioCache(Base):
    __tablename__ = 'lesson_audio_cache'

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    lesson_id = Column(UUID(as_uuid=True), ForeignKey('lessons.id', ondelete="CASCADE"), nullable=False, index=True)
    language = Column(String(10), nullable=False, index=True)  # 'en', 'ha', 'fr'
    content_hash = Column(String(64), nullable=False, index=True)
    audio_url = Column(String, nullable=False)
    duration_seconds = Column(Float, nullable=True)
    file_size_bytes = Column(Integer, nullable=True)
    format = Column(String(10), default="mp3")
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())

    lesson = relationship("Lesson", backref=backref("audio_caches", cascade="all, delete"))

    __table_args__ = (
        UniqueConstraint('lesson_id', 'language', 'content_hash', name='uq_lesson_audio_lang_hash'),
        Index('ix_lesson_audio_lookup', 'lesson_id', 'language'),
    )


# 2. The Channel Table (The "Room")
class Channel(Base):
    __tablename__ = 'channels'
    
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    name = Column(String, nullable=True) # DMs don't need names, group chats do
    type = Column(SQLEnum(ChannelType), nullable=False)
    
    # If it's a course chat, link it directly to the course!
    course_id = Column(UUID(as_uuid=True), ForeignKey('courses.id', ondelete="CASCADE"), nullable=True)
    org_id = Column(UUID(as_uuid=True), ForeignKey('Organisations.id', ondelete="CASCADE"), nullable=True)
    
    # Requirements Check: Admin Privileges / Broadcasts
    is_announcement_only = Column(Boolean, default=False)
    
    created_at = Column(DateTime(timezone=True), default=datetime.now(timezone.utc))
    created_by_id = Column(UUID(as_uuid=True), ForeignKey('user.id', ondelete="SET NULL"), nullable=True)

    # Relationships
    members = relationship("ChannelMember", back_populates="channel", cascade="all, delete-orphan")
    messages = relationship("Message", back_populates="channel", cascade="all, delete-orphan")
    course = relationship("Course", foreign_keys=[course_id], lazy="select")


# 3. The Junction Table (Who is in the Room?)
class ChannelMember(Base):
    __tablename__ = 'channel_members'
    
    channel_id = Column(UUID(as_uuid=True), ForeignKey('channels.id', ondelete="CASCADE"), primary_key=True)
    user_id = Column(UUID(as_uuid=True), ForeignKey('user.id', ondelete="CASCADE"), primary_key=True, index=True)
    
    # Distinguish between an admin (can post in announcement chats) and a standard member
    role = Column(String, default="member", nullable=False) 
    joined_at = Column(DateTime(timezone=True), server_default=func.now())
    last_read_at = Column(DateTime(timezone=True), nullable=True)

    # Relationships
    channel = relationship("Channel", back_populates="members")
    user = relationship("User") # Assuming your User table is named 'user'


# 4. The Message Table (The Payload)
class Message(Base):
    __tablename__ = 'messages'
    
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    channel_id = Column(UUID(as_uuid=True), ForeignKey('channels.id', ondelete="CASCADE"), nullable=False, index=True)
    sender_id = Column(UUID(as_uuid=True), ForeignKey('user.id', ondelete="CASCADE"), nullable=False)
    
    type = Column(String, default="text", nullable=False)
    
    # The actual text, or the CDN link if type == FILE
    content = Column(String, nullable=False) 
    
    # Requirements Check: Polls
    # Storing poll data as JSONB allows us to keep the schema clean without needing 3 more tables
    # Example payload: {"question": "Best day for test?", "options": {"A": "Monday", "B": "Friday"}}
    metadata_payload = Column(JSONB, nullable=True) 
    
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        Index("ix_messages_channel_created_at", "channel_id", "created_at"),
    )

    # Relationships
    channel = relationship("Channel", back_populates="messages")
    sender = relationship("User")

# --- SELF STUDY & AI ASSESSMENTS MODULE ---

class StudyMaterial(Base):
    __tablename__ = "study_materials"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    user_id = Column(UUID(as_uuid=True), ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True)
    
    title = Column(String, nullable=False)
    source_type = Column(String, nullable=False)
    content = Column(String, nullable=True) 
    file_url = Column(String, nullable=True) 
    
    # --- ADD THIS LOCKING FLAG ---
    is_generating = Column(Boolean, default=False, nullable=False) 
    
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    # Relationships
    user = relationship("User", backref="study_materials")
    flashcards = relationship("Flashcard", back_populates="material", cascade="all, delete-orphan")
    questions = relationship("Question", back_populates="material", cascade="all, delete-orphan")
    journals = relationship("Journal", secondary="journal_materials", back_populates="materials")

class Journal(Base):
    __tablename__ = "journals"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    user_id = Column(UUID(as_uuid=True), ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True)
    
    title = Column(String, nullable=False)
    description = Column(String, nullable=True)
    color = Column(String, default="teal")
    icon = Column(String, default="book")
    study_guide = Column(Text, nullable=True)
    is_generating = Column(Boolean, default=False, nullable=False)
    
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    # Relationships
    user = relationship("User", backref="journals")
    materials = relationship("StudyMaterial", secondary="journal_materials", back_populates="journals")
    flashcards = relationship("Flashcard", back_populates="journal", cascade="all, delete-orphan")
    questions = relationship("Question", back_populates="journal", cascade="all, delete-orphan")

class JournalMaterial(Base):
    __tablename__ = "journal_materials"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    journal_id = Column(UUID(as_uuid=True), ForeignKey("journals.id", ondelete="CASCADE"), nullable=False, index=True)
    material_id = Column(UUID(as_uuid=True), ForeignKey("study_materials.id", ondelete="CASCADE"), nullable=False, index=True)
    order_index = Column(Integer, default=0, nullable=False)
    added_at = Column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        UniqueConstraint("journal_id", "material_id", name="uq_journal_material"),
    )

class Flashcard(Base):
    __tablename__ = "flashcards"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    user_id = Column(UUID(as_uuid=True), ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True)
    material_id = Column(UUID(as_uuid=True), ForeignKey("study_materials.id", ondelete="SET NULL"), nullable=True, index=True)
    journal_id = Column(UUID(as_uuid=True), ForeignKey("journals.id", ondelete="CASCADE"), nullable=True, index=True)
    
    front = Column(String, nullable=False)
    back = Column(String, nullable=False)
    
    # --- Spaced Repetition (SRS) Core Data (SM-2 Algorithm) ---
    repetitions = Column(Integer, default=0, nullable=False) 
    ease_factor = Column(Float, default=2.5, nullable=False) 
    interval_days = Column(Integer, default=0, nullable=False) 
    next_review_date = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        Index("ix_flashcards_user_next_review", "user_id", "next_review_date"),
    )

    # Relationships
    material = relationship("StudyMaterial", back_populates="flashcards")
    journal = relationship("Journal", back_populates="flashcards")
    user = relationship("User", backref="flashcards")

class Question(Base):
    __tablename__ = "questions"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    user_id = Column(UUID(as_uuid=True), ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True)
    material_id = Column(UUID(as_uuid=True), ForeignKey("study_materials.id", ondelete="CASCADE"), nullable=True, index=True)
    journal_id = Column(UUID(as_uuid=True), ForeignKey("journals.id", ondelete="CASCADE"), nullable=True, index=True)
    
    question_text = Column(String, nullable=False)
    options = Column(JSONB, nullable=False) # Stores the array of strings: ["A", "B", "C", "D"]
    answer_index = Column(Integer, nullable=False) # The integer index of the correct option
    explanation = Column(String, nullable=True)
    
    difficulty = Column(String, default="standard") 
    image_url = Column(String, nullable=True)
    topic = Column(String(150), nullable=True)
    exam_type = Column(String(50), nullable=True)
    exam_year = Column(Integer, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    # Relationships
    material = relationship("StudyMaterial", back_populates="questions")
    journal = relationship("Journal", back_populates="questions")
    user = relationship("User", backref="study_questions")

class StoreProduct(Base):
    __tablename__ = "store_products"

    id = Column(String(100), primary_key=True)                 # unique slug e.g. 'free', 'pro', 'starter_booster', 'coins_50'
    name = Column(String(255), nullable=False)                 # Display title e.g. "Pro Scholar", "Starter Booster"
    category = Column(String(50), nullable=False, index=True)  # 'plan', 'booster', 'coins', 'org_plan', 'org_seats'
    price = Column(Float, nullable=False)                      # Major unit NGN (e.g. 2500.0)
    badge = Column(String(50), nullable=True)                  # e.g. "MOST POPULAR", "BEST VALUE", "QUICK TOP-UP"
    description = Column(Text, nullable=True)
    interval = Column(String(50), default="one-time")          # 'month', 'one-time', 'forever'
    features = Column(JSONB, default=list)                     # List of feature bullet points

    # Unified Authoritative Entitlements for Scholar Plans
    materials_limit = Column(Integer, nullable=True)           # Total document upload slots (e.g. 25, 45, or None for unlimited)
    generations_limit = Column(Integer, nullable=True)         # Per-cycle monthly AI generations allowance (e.g. 40, 100, or None)
    exam_quota = Column(Integer, nullable=True)                # Monthly practice exam simulations allowance (e.g. 10, 40, or None)

    # Consumable Booster & Coin Additions
    bonus_materials = Column(Integer, default=0, nullable=False)
    bonus_generations = Column(Integer, default=0, nullable=False)
    bonus_coins = Column(Integer, default=0, nullable=False)
    plan_id = Column(String(50), nullable=True)
    org_seats = Column(Integer, default=0, nullable=False)

    is_active = Column(Boolean, default=True, nullable=False, index=True)
    display_order = Column(Integer, default=0, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    @property
    def label(self) -> str:
        """Backwards-compatible alias for plan label."""
        return self.name

# 2. The Subscription table
class UserSubscription(Base):
    __tablename__ = "user_subscriptions"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    user_id = Column(UUID(as_uuid=True), ForeignKey("user.id", ondelete="CASCADE"), unique=True, nullable=False)
    
    # Foreign Key pointing to the unified store_products table
    plan_id = Column(String(100), ForeignKey("store_products.id"), default="free", nullable=False) 
    
    materials_uploaded = Column(Integer, default=0, nullable=False)
    bonus_materials = Column(Integer, default=0, nullable=False)
    bonus_generations = Column(Integer, default=0, nullable=False)
    generations_used = Column(Integer, default=0, nullable=False)
    cycle_start_date = Column(DateTime(timezone=True), server_default=func.now())

    # Subscription Lifecycle, Expiration & Billing Cycle Fields
    expires_at = Column(DateTime(timezone=True), nullable=True, index=True)
    grace_period_until = Column(DateTime(timezone=True), nullable=True)
    billing_cycle = Column(String(20), default="one-time", nullable=False)  # month, quarter, year, one-time
    status = Column(String(30), default="active", nullable=False, index=True)  # active, grace_period, expired, cancelled
    auto_renew = Column(Boolean, default=False, nullable=False)
    last_reminder_sent = Column(String(50), nullable=True)

    # Relationships
    user = relationship("User", backref="subscription")
    plan = relationship("StoreProduct", foreign_keys=[plan_id]) # Access sub.plan.materials_limit and sub.plan.generations_limit

class AIChatDailyUsage(Base):
    __tablename__ = "ai_chat_daily_usage"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    user_id = Column(UUID(as_uuid=True), ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True)
    usage_date = Column(Date, default=func.current_date(), nullable=False, index=True)
    query_count = Column(Integer, default=0, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        UniqueConstraint("user_id", "usage_date", name="_user_ai_chat_daily_date_uc"),
        Index("ix_ai_chat_user_date", "user_id", "usage_date"),
    )

    user = relationship("User", backref="chat_daily_usages")

class Connection(Base):
    __tablename__ = "connections"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    
    # Who sent it
    requester_id = Column(UUID(as_uuid=True), ForeignKey("user.id", ondelete="CASCADE"), nullable=False)
    # Who received it
    addressee_id = Column(UUID(as_uuid=True), ForeignKey("user.id", ondelete="CASCADE"), nullable=False)
    
    # "pending", "accepted", "declined"
    status = Column(String, default="pending", nullable=False) 
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    # Prevent someone from spamming multiple requests to the same person
    __table_args__ = (
        UniqueConstraint('requester_id', 'addressee_id', name='_requester_addressee_uc'),
        Index('ix_connections_addressee_status', 'addressee_id', 'status'),
        Index('ix_connections_requester_status', 'requester_id', 'status'),
    )

    # Relationships to easily fetch the User objects
    requester = relationship("User", foreign_keys=[requester_id])
    addressee = relationship("User", foreign_keys=[addressee_id])
class JobStatus(str, enum.Enum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"
from sqlalchemy import Column, String, DateTime, Enum as SAEnum, JSON, Text
class CourseDraftJob(Base):
    __tablename__ = "course_draft_jobs"

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    user_id = Column(String, nullable=False, index=True)
    topic = Column(String, nullable=False)
    context = Column(Text, nullable=True)

    status = Column(SAEnum(JobStatus), default=JobStatus.PENDING, nullable=False)
    result = Column(JSON, nullable=True)     # populated on SUCCESS
    error = Column(Text, nullable=True)      # populated on FAILED, safe-to-show message

    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())

# Add this alongside your existing models

class Playlist(Base):
    __tablename__ = 'playlists'
    
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    name = Column(String, nullable=False)
    description = Column(String, nullable=True)
    
    
    # Links to the existing 'user' table
    creator_id = Column(UUID(as_uuid=True), ForeignKey('user.id', ondelete="CASCADE"), nullable=False, index=True)
    org_id = Column(UUID(as_uuid=True), ForeignKey(Organisation.id, ondelete = "CASCADE"), nullable = True, index=True)
    image_url= Column(String, nullable=True)
    rating = Column(Float, default=0.0, nullable=False)
    is_public = Column(Boolean, default=True, nullable=False)
    
    # Matches your existing timestamp pattern
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())

    # Relationships
    creator = relationship("User", backref="playlists")
    playlist_courses = relationship("PlaylistCourse", back_populates="playlist", order_by="PlaylistCourse.order_index", cascade="all, delete-orphan")


class PlaylistCourse(Base):
    __tablename__ = 'playlist_courses'
    
    # Links the specific playlist and course together
    playlist_id = Column(UUID(as_uuid=True), ForeignKey('playlists.id', ondelete="CASCADE"), primary_key=True)
    course_id = Column(UUID(as_uuid=True), ForeignKey('courses.id', ondelete="CASCADE"), primary_key=True, index=True)
    
    # Mirrors the sorting logic you used in your Module and Lesson tables
    order_index = Column(Integer, nullable=False, default=0) 
    added_at = Column(DateTime(timezone=True), server_default=func.now())

    # Relationships
    playlist = relationship("Playlist", back_populates="playlist_courses")
    course = relationship("Course") # Allows you to easily query the full course data via the playlist

class PlaylistEnrollment(Base):
    __tablename__ = 'playlist_enrollments'
    
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    playlist_id = Column(UUID(as_uuid=True), ForeignKey('playlists.id', ondelete="CASCADE"), nullable=False, index=True)
    student_id = Column(UUID(as_uuid=True), ForeignKey('user.id', ondelete="CASCADE"), nullable=False, index=True)
    
    enrolled_at = Column(DateTime(timezone=True), server_default=func.now())
    completed_at = Column(DateTime(timezone=True), nullable=True)
    progress = Column(Float, default=0.0) # 0 to 100
    
    __table_args__ = (
        Index("ix_playlist_enrollments_student_playlist", "student_id", "playlist_id"),
    )

    # Relationships
    playlist = relationship("Playlist", backref="enrollments")
    student = relationship("User", backref="playlist_enrollments")

class RefreshToken(Base):
    __tablename__ = "refresh_tokens"
 
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(UUID(as_uuid=True), ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True)
 
    # The opaque token string itself. Store a HASH of it, not the raw value —
    # same principle as passwords: if your DB leaks, raw refresh tokens in
    # plaintext are instant account takeover for every user. Hash with sha256
    # (fast hash is fine here — these are already high-entropy random tokens,
    # unlike passwords, so we're not defending against brute force, just DB leaks).
    token_hash = Column(String, unique=True, nullable=False, index=True)
 
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    expires_at = Column(DateTime(timezone=True), nullable=False)
 
    # Set when this token has been used to mint a new one (rotation) or
    # explicitly revoked (logout). A non-null revoked_at means "dead, don't honor."
    revoked_at = Column(DateTime(timezone=True), nullable=True)
 
    # Optional but recommended: track device/user-agent so users can see
    # "active sessions" and revoke individual ones later.
    device_label = Column(String, nullable=True)
 
    # cascade / passive_deletes belong on the ONE side (User.refresh_tokens), so they go
    # inside backref(...). Putting cascade="delete-orphan" on this many-to-one side
    # makes SQLAlchemy raise ArgumentError the first time any query touches the ORM.
    # ON DELETE CASCADE on the foreign key does the real deleting in Postgres.
    user = relationship(
        "models.User",
        backref=backref("refresh_tokens", cascade="all, delete-orphan", passive_deletes=True),
    )


# =========================================================================
# COHORTS, TRAININGS & SCHEDULED EXAMS
# =========================================================================

class Cohort(Base):
    __tablename__ = "cohorts"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    organisation_id = Column(UUID(as_uuid=True), ForeignKey("Organisations.id", ondelete="CASCADE"), nullable=False, index=True)
    name = Column(String, nullable=False)
    description = Column(Text, nullable=True)
    start_date = Column(DateTime(timezone=True), nullable=False)
    end_date = Column(DateTime(timezone=True), nullable=False)
    status = Column(String, nullable=False, default="upcoming")  # upcoming, active, completed, archived
    banner_url = Column(String, nullable=True)
    created_by = Column(UUID(as_uuid=True), ForeignKey("user.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    # Relationships
    organisation = relationship("Organisation", back_populates="cohorts")
    creator = relationship("User", foreign_keys=[created_by])
    members = relationship("CohortMember", back_populates="cohort", cascade="all, delete-orphan")
    courses = relationship("CohortCourse", back_populates="cohort", cascade="all, delete-orphan", order_by="CohortCourse.order_index")
    exams = relationship("CohortExam", back_populates="cohort", cascade="all, delete-orphan")

    __table_args__ = (
        Index("ix_cohorts_org_status", "organisation_id", "status"),
        Index("ix_cohorts_dates", "organisation_id", "start_date", "end_date"),
    )


class CohortMember(Base):
    __tablename__ = "cohort_members"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    cohort_id = Column(UUID(as_uuid=True), ForeignKey("cohorts.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(UUID(as_uuid=True), ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True)
    status = Column(String, nullable=False, default="enrolled")  # enrolled, active, completed, dropped
    enrolled_at = Column(DateTime(timezone=True), server_default=func.now())
    completed_at = Column(DateTime(timezone=True), nullable=True)

    # Relationships
    cohort = relationship("Cohort", back_populates="members")
    user = relationship("User", backref="cohort_memberships")

    __table_args__ = (
        UniqueConstraint("cohort_id", "user_id", name="uq_cohort_member"),
        Index("ix_cohort_members_user", "user_id", "cohort_id"),
    )


class CohortCourse(Base):
    __tablename__ = "cohort_courses"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    cohort_id = Column(UUID(as_uuid=True), ForeignKey("cohorts.id", ondelete="CASCADE"), nullable=False, index=True)
    course_id = Column(UUID(as_uuid=True), ForeignKey("courses.id", ondelete="CASCADE"), nullable=False, index=True)
    order_index = Column(Integer, nullable=False, default=0)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    # Relationships
    cohort = relationship("Cohort", back_populates="courses")
    course = relationship("Course")

    __table_args__ = (
        UniqueConstraint("cohort_id", "course_id", name="uq_cohort_course"),
        Index("ix_cohort_courses_cohort", "cohort_id", "order_index"),
    )


class CohortExam(Base):
    __tablename__ = "cohort_exams"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    cohort_id = Column(UUID(as_uuid=True), ForeignKey("cohorts.id", ondelete="CASCADE"), nullable=False, index=True)
    title = Column(String, nullable=False)
    description = Column(Text, nullable=True)
    instructions = Column(Text, nullable=True)
    opens_at = Column(DateTime(timezone=True), nullable=False)
    closes_at = Column(DateTime(timezone=True), nullable=False)
    duration_minutes = Column(Integer, nullable=False, default=60)
    pass_percentage = Column(Float, nullable=False, default=70.0)
    max_attempts = Column(Integer, nullable=False, default=1)
    shuffle_questions = Column(Boolean, nullable=False, default=True)
    show_immediate_results = Column(Boolean, nullable=False, default=False)
    calculator_type = Column(String, nullable=False, default="none")  # "none", "basic", "scientific"
    security_mode = Column(String, nullable=False, default="monitored")  # strict (immediate auto-submit), monitored (warnings counter), relaxed
    max_violations = Column(Integer, nullable=False, default=2)
    created_by = Column(UUID(as_uuid=True), ForeignKey("user.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    # Relationships
    cohort = relationship("Cohort", back_populates="exams")
    creator = relationship("User", foreign_keys=[created_by])
    questions = relationship("CohortExamQuestion", back_populates="exam", cascade="all, delete-orphan", order_by="CohortExamQuestion.order_index")
    submissions = relationship("CohortExamSubmission", back_populates="exam", cascade="all, delete-orphan")

    __table_args__ = (
        Index("ix_cohort_exams_cohort_window", "cohort_id", "opens_at", "closes_at"),
    )


class CohortExamQuestion(Base):
    __tablename__ = "cohort_exam_questions"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    exam_id = Column(UUID(as_uuid=True), ForeignKey("cohort_exams.id", ondelete="CASCADE"), nullable=False, index=True)
    scenario_text = Column(Text, nullable=True)  # Optional preceding case study, vignette, or passage
    question_text = Column(Text, nullable=False)
    options = Column(JSONB, nullable=False)  # List of strings e.g. ["Option A", "Option B", "Option C", "Option D"]
    correct_index = Column(Integer, nullable=False, default=0)  # 0-indexed correct option
    explanation = Column(Text, nullable=True)
    points = Column(Float, nullable=False, default=1.0)
    order_index = Column(Integer, nullable=False, default=0)

    # Relationships
    exam = relationship("CohortExam", back_populates="questions")


class CohortExamSubmission(Base):
    __tablename__ = "cohort_exam_submissions"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    exam_id = Column(UUID(as_uuid=True), ForeignKey("cohort_exams.id", ondelete="CASCADE"), nullable=False, index=True)
    cohort_id = Column(UUID(as_uuid=True), ForeignKey("cohorts.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(UUID(as_uuid=True), ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True)
    attempt_number = Column(Integer, nullable=False, default=1)
    started_at = Column(DateTime(timezone=True), server_default=func.now())
    submitted_at = Column(DateTime(timezone=True), nullable=True)
    duration_seconds = Column(Integer, default=0)
    score = Column(Float, default=0.0)
    max_score = Column(Float, default=0.0)
    percentage = Column(Float, default=0.0)
    passed = Column(Boolean, default=False)
    answers = Column(JSONB, nullable=True)  # List of {question_id, chosen_index, correct_index, is_correct, points}
    status = Column(String, default="in_progress")  # in_progress, submitted, timed_out, graded, flagged_violation
    violations_count = Column(Integer, default=0)
    violation_log = Column(JSONB, nullable=True)  # List of {"timestamp": str, "type": str, "details": str}
    session_token = Column(String, nullable=True)  # Single-device active session binding

    # Relationships
    exam = relationship("CohortExam", back_populates="submissions")
    user = relationship("User", backref="cohort_exam_submissions")

    __table_args__ = (
        Index("ix_cohort_exam_sub_user_exam", "exam_id", "user_id"),
        Index("ix_cohort_exam_sub_cohort", "cohort_id", "user_id"),
    )


class NotificationBroadcast(Base):
    __tablename__ = "notification_broadcasts"

    id = Column(Integer, primary_key=True, index=True)
    sender_id = Column(UUID(as_uuid=True), ForeignKey("user.id", ondelete="SET NULL"), nullable=True)
    sender_username = Column(String, nullable=True)
    title = Column(String, nullable=False)
    body = Column(Text, nullable=False)
    subtitle = Column(String, nullable=True)
    image_url = Column(String, nullable=True)
    action_route = Column(String, nullable=True)
    action_button_label = Column(String, nullable=True)
    audience = Column(String, default="all")  # all, students, teachers, admins, unverified, test_me
    targeted_devices_count = Column(Integer, default=0)
    delivered_count = Column(Integer, default=0)
    failed_count = Column(Integer, default=0)
    priority = Column(Integer, default=10)
    ttl_seconds = Column(Integer, default=86400)
    onesignal_id = Column(String, nullable=True)
    status = Column(String, default="completed")  # completed, partial, failed, test
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    sender = relationship("User", foreign_keys=[sender_id])


class UserNotification(Base):
    __tablename__ = "user_notifications"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    user_id = Column(UUID(as_uuid=True), ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True)
    sender_id = Column(UUID(as_uuid=True), ForeignKey("user.id", ondelete="SET NULL"), nullable=True)
    title = Column(String, nullable=False)
    body = Column(Text, nullable=False)
    category = Column(String, default="general", index=True)  # "chat", "mentions", "courses", "exams", "cohorts", "platform"
    action_route = Column(String, nullable=True)             # e.g., "/chat?channel=...", "/member/..."
    data_payload = Column(JSONB, nullable=True)
    is_read = Column(Boolean, default=False, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)

    user = relationship("User", foreign_keys=[user_id], backref=backref("notifications", cascade="all, delete-orphan"))
    sender = relationship("User", foreign_keys=[sender_id])


class CourseDiscussion(Base):
    __tablename__ = "course_discussions"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    course_id = Column(UUID(as_uuid=True), ForeignKey("courses.id", ondelete="CASCADE"), nullable=False, index=True)
    module_id = Column(UUID(as_uuid=True), ForeignKey("modules.id", ondelete="SET NULL"), nullable=True, index=True)
    user_id = Column(UUID(as_uuid=True), ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True)
    title = Column(String(255), nullable=False)
    content = Column(Text, nullable=False)
    category = Column(String(50), default="question", index=True)  # question, idea, discussion, resource
    upvotes_count = Column(Integer, default=0)
    replies_count = Column(Integer, default=0)
    is_pinned = Column(Boolean, default=False)
    is_resolved = Column(Boolean, default=False, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    course = relationship("Course", backref="discussions")
    module = relationship("Module")
    author = relationship("User", foreign_keys=[user_id])
    replies = relationship("CourseDiscussionReply", back_populates="discussion", cascade="all, delete-orphan", order_by="CourseDiscussionReply.created_at.asc()")


class CourseDiscussionReply(Base):
    __tablename__ = "course_discussion_replies"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    discussion_id = Column(UUID(as_uuid=True), ForeignKey("course_discussions.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(UUID(as_uuid=True), ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True)
    content = Column(Text, nullable=False)
    upvotes_count = Column(Integer, default=0)
    is_endorsed = Column(Boolean, default=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    discussion = relationship("CourseDiscussion", back_populates="replies")
    author = relationship("User", foreign_keys=[user_id])


class CourseDiscussionUpvote(Base):
    __tablename__ = "course_discussion_upvotes"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(UUID(as_uuid=True), ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True)
    discussion_id = Column(UUID(as_uuid=True), ForeignKey("course_discussions.id", ondelete="CASCADE"), nullable=True, index=True)
    reply_id = Column(UUID(as_uuid=True), ForeignKey("course_discussion_replies.id", ondelete="CASCADE"), nullable=True, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        UniqueConstraint("user_id", "discussion_id", name="uq_user_discussion_upvote"),
        UniqueConstraint("user_id", "reply_id", name="uq_user_reply_upvote"),
    )


class PaymentTransaction(Base):
    __tablename__ = "payment_transactions"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    reference = Column(String(100), unique=True, nullable=False, index=True)
    gateway = Column(String(50), default="paystack", index=True)  # paystack, stripe, flutterwave
    user_id = Column(UUID(as_uuid=True), ForeignKey("user.id", ondelete="SET NULL"), nullable=True, index=True)
    organisation_id = Column(UUID(as_uuid=True), ForeignKey("Organisations.id", ondelete="SET NULL"), nullable=True, index=True)

    amount = Column(Float, nullable=False)                         # In major currency unit (e.g. 5000.0 NGN)
    currency = Column(String(10), default="NGN")                   # NGN, USD, etc.
    status = Column(String(30), default="pending", index=True)      # pending, success, failed, abandoned
    purpose = Column(String(50), nullable=False, index=True)       # study_credits, org_seats, plan_upgrade, course_purchase

    metadata_payload = Column(JSONB, default=dict)
    gateway_response = Column(JSONB, default=dict)

    paid_at = Column(DateTime(timezone=True), nullable=True)
    fulfilled_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    user = relationship("User", foreign_keys=[user_id])
    organisation = relationship("Organisation", foreign_keys=[organisation_id])



# ── SELF-STUDY PACK MARKETPLACE & COMMUNITY HUB ─────────────────────────────

class StudyPack(Base):
    __tablename__ = "study_packs"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    creator_id = Column(UUID(as_uuid=True), ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True)

    title = Column(String(255), nullable=False, index=True)
    description = Column(Text, nullable=True)
    category = Column(String(100), default="General", nullable=False, index=True)
    theme_gradient = Column(String(100), default="purple_indigo", nullable=False)
    cover_image_url = Column(String, nullable=True)

    price_coins = Column(Integer, default=0, nullable=False, index=True)
    is_official = Column(Boolean, default=False, nullable=False, index=True)
    status = Column(String(50), default="pending_review", nullable=False, index=True)  # pending_review, approved, rejected
    admin_review_notes = Column(Text, nullable=True)
    reward_coins_granted = Column(Integer, default=0, nullable=False)

    downloads_count = Column(Integer, default=0, nullable=False)
    likes_count = Column(Integer, default=0, nullable=False)

    # Immutable JSON snapshot of { material_title, material_content, source_type, flashcards: [...], questions: [...] }
    pack_data = Column(JSONB, default=dict, nullable=False)
    source_material_id = Column(UUID(as_uuid=True), ForeignKey("study_materials.id", ondelete="SET NULL"), nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)
    approved_at = Column(DateTime(timezone=True), nullable=True)

    # Relationships
    creator = relationship("User", foreign_keys=[creator_id], backref="created_study_packs")
    downloads = relationship("StudyPackDownload", back_populates="pack", cascade="all, delete-orphan")
    likes = relationship("StudyPackLike", back_populates="pack", cascade="all, delete-orphan")


class StudyPackDownload(Base):
    __tablename__ = "study_pack_downloads"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    pack_id = Column(UUID(as_uuid=True), ForeignKey("study_packs.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(UUID(as_uuid=True), ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True)

    coins_spent = Column(Integer, default=0, nullable=False)
    imported_material_id = Column(UUID(as_uuid=True), ForeignKey("study_materials.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)

    __table_args__ = (
        UniqueConstraint("pack_id", "user_id", name="uq_study_pack_user_download"),
    )

    pack = relationship("StudyPack", back_populates="downloads")
    user = relationship("User", backref="pack_downloads")
    imported_material = relationship("StudyMaterial", foreign_keys=[imported_material_id])


class StudyPackLike(Base):
    __tablename__ = "study_pack_likes"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    pack_id = Column(UUID(as_uuid=True), ForeignKey("study_packs.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(UUID(as_uuid=True), ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        UniqueConstraint("pack_id", "user_id", name="uq_study_pack_user_like"),
    )

    pack = relationship("StudyPack", back_populates="likes")
    user = relationship("User", backref="pack_likes")


class StudyBundle(Base):
    __tablename__ = "study_bundles"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    title = Column(String(255), nullable=False, index=True)
    description = Column(Text, nullable=True)
    category = Column(String(100), default="General", nullable=False, index=True)
    theme_gradient = Column(String(100), default="purple_indigo", nullable=False)
    banner_url = Column(String, nullable=True)

    price_coins = Column(Integer, default=0, nullable=False, index=True)
    discount_percentage = Column(Integer, default=0, nullable=False)
    is_official = Column(Boolean, default=True, nullable=False, index=True)
    status = Column(String(50), default="approved", nullable=False, index=True)
    downloads_count = Column(Integer, default=0, nullable=False)

    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)

    items = relationship("StudyBundleItem", back_populates="bundle", cascade="all, delete-orphan")


class StudyBundleItem(Base):
    __tablename__ = "study_bundle_items"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    bundle_id = Column(UUID(as_uuid=True), ForeignKey("study_bundles.id", ondelete="CASCADE"), nullable=False, index=True)
    pack_id = Column(UUID(as_uuid=True), ForeignKey("study_packs.id", ondelete="CASCADE"), nullable=False, index=True)
    order_index = Column(Integer, default=0, nullable=False)

    bundle = relationship("StudyBundle", back_populates="items")
    pack = relationship("StudyPack")


# ── STUDY PARTNERSHIPS & ACCOUNTABILITY DUOS ──────────────────────────────

class StudyPartnership(Base):
    __tablename__ = "study_partnerships"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    user_a_id = Column(UUID(as_uuid=True), ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True)
    user_b_id = Column(UUID(as_uuid=True), ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True)

    status = Column(String(30), default="pending", nullable=False, index=True)  # pending, active, paused, dissolved

    # Target Focus
    goal_type = Column(String(50), default="cbt_exam", nullable=False)          # cbt_exam, course, daily_habit
    target_exam = Column(String(100), default="General CBT", nullable=True)
    target_subjects = Column(JSONB, default=list, nullable=False)
    daily_target_minutes = Column(Integer, default=30, nullable=False)
    daily_target_questions = Column(Integer, default=15, nullable=False)

    # Duo Streak
    duo_streak = Column(Integer, default=0, nullable=False)
    best_duo_streak = Column(Integer, default=0, nullable=False)
    last_duo_streak_date = Column(Date, nullable=True)

    # Daily Activity Tracking
    user_a_last_study_date = Column(Date, nullable=True)
    user_b_last_study_date = Column(Date, nullable=True)
    user_a_today_minutes = Column(Integer, default=0, nullable=False)
    user_b_today_minutes = Column(Integer, default=0, nullable=False)
    user_a_today_questions = Column(Integer, default=0, nullable=False)
    user_b_today_questions = Column(Integer, default=0, nullable=False)

    # Nudge Cooldown
    last_nudge_at = Column(DateTime(timezone=True), nullable=True)
    last_nudge_by_id = Column(UUID(as_uuid=True), ForeignKey("user.id", ondelete="SET NULL"), nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    user_a = relationship("User", foreign_keys=[user_a_id], backref="partnerships_as_a")
    user_b = relationship("User", foreign_keys=[user_b_id], backref="partnerships_as_b")
    challenges = relationship("PartnerChallenge", back_populates="partnership", cascade="all, delete-orphan")


class PartnerChallenge(Base):
    __tablename__ = "partner_challenges"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    partnership_id = Column(UUID(as_uuid=True), ForeignKey("study_partnerships.id", ondelete="CASCADE"), nullable=False, index=True)
    challenger_id = Column(UUID(as_uuid=True), ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True)
    challenged_id = Column(UUID(as_uuid=True), ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True)
    pack_id = Column(UUID(as_uuid=True), ForeignKey("study_packs.id", ondelete="SET NULL"), nullable=True, index=True)

    challenge_type = Column(String(50), default="quickfire_duel", nullable=False)  # quickfire_duel, cbt_past_questions, quiz_duel
    title = Column(String(255), nullable=False)
    subject = Column(String(100), default="General", nullable=False)

    # Seeded Question Payload (Snapshot ensuring both take identical 15 questions)
    question_snapshot = Column(JSONB, default=list, nullable=False)
    total_questions = Column(Integer, default=15, nullable=False)
    duration_seconds = Column(Integer, default=180, nullable=False)

    # Status: challenger_done, completed, expired
    status = Column(String(30), default="challenger_done", nullable=False, index=True)

    challenger_score = Column(Integer, nullable=True)
    challenger_time_seconds = Column(Integer, nullable=True)
    challenger_breakdown = Column(JSONB, default=dict)
    challenger_completed_at = Column(DateTime(timezone=True), nullable=True)

    challenged_score = Column(Integer, nullable=True)
    challenged_time_seconds = Column(Integer, nullable=True)
    challenged_breakdown = Column(JSONB, default=dict)
    challenged_completed_at = Column(DateTime(timezone=True), nullable=True)

    winner_id = Column(UUID(as_uuid=True), ForeignKey("user.id", ondelete="SET NULL"), nullable=True)
    coins_awarded = Column(Integer, default=0, nullable=False)
    wager_amount = Column(Integer, default=0, nullable=False)
    is_escrowed = Column(Boolean, default=False, nullable=False)

    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)

    partnership = relationship("StudyPartnership", back_populates="challenges")
    challenger = relationship("User", foreign_keys=[challenger_id])
    challenged = relationship("User", foreign_keys=[challenged_id])
    pack = relationship("StudyPack")


class PartnershipSharedPack(Base):
    __tablename__ = "partnership_shared_packs"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    partnership_id = Column(UUID(as_uuid=True), ForeignKey("study_partnerships.id", ondelete="CASCADE"), nullable=False, index=True)
    pack_id = Column(UUID(as_uuid=True), ForeignKey("study_packs.id", ondelete="CASCADE"), nullable=False, index=True)
    sender_id = Column(UUID(as_uuid=True), ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True)
    recipient_id = Column(UUID(as_uuid=True), ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True)
    status = Column(String(30), default="pending", nullable=False, index=True)  # pending, accepted, declined
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)
    accepted_at = Column(DateTime(timezone=True), nullable=True)

    partnership = relationship("StudyPartnership", backref="shared_packs")
    pack = relationship("StudyPack")
    sender = relationship("User", foreign_keys=[sender_id])
    recipient = relationship("User", foreign_keys=[recipient_id])


class CoinTransaction(Base):
    __tablename__ = "coin_transactions"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    user_id = Column(UUID(as_uuid=True), ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True)
    amount = Column(Integer, nullable=False)  # positive for reward, negative for spend
    category = Column(String(50), nullable=False, index=True)  # streak_milestone, objective, duel_win, duel_complete, pack_share, streak_shield
    source_type = Column(String(50), nullable=True)  # partnership, challenge, objective, pack
    reference_id = Column(String(100), nullable=True)
    description = Column(String(255), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)

    user = relationship("User", backref="coin_transactions")


class PlatformObjective(Base):
    __tablename__ = "platform_objectives"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    code = Column(String(50), unique=True, nullable=False, index=True)
    title = Column(String(100), nullable=False)
    description = Column(String(255), nullable=False)
    category = Column(String(50), default="general", nullable=False)  # courses, streaks, self_study, duels, sharing
    metric_event = Column(String(50), default="general", nullable=False, index=True)
    target_value = Column(Integer, default=1, nullable=False)
    target_unit = Column(String(30), default="count", nullable=False)  # days, minutes, questions, courses
    coin_reward = Column(Integer, default=50, nullable=False)
    badge_reward_slug = Column(String(50), nullable=True)  # Optional badge awarded on objective claim
    icon = Column(String(50), default="EMOJI_TROPHY", nullable=False)
    is_active = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class UserObjectiveProgress(Base):
    __tablename__ = "user_objective_progress"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    user_id = Column(UUID(as_uuid=True), ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True)
    objective_code = Column(String(50), nullable=False, index=True)
    current_value = Column(Integer, default=0, nullable=False)
    target_value = Column(Integer, default=1, nullable=False)
    is_completed = Column(Boolean, default=False, nullable=False)
    completed_at = Column(DateTime(timezone=True), nullable=True)
    is_claimed = Column(Boolean, default=False, nullable=False)
    claimed_at = Column(DateTime(timezone=True), nullable=True)

    user = relationship("User", backref="objective_progress")


# ─────────────────────────────────────────────────────────────────────────────
# 10. PROMO CODES, GAMIFICATION BADGES & CAMPUS AMBASSADORS
# ─────────────────────────────────────────────────────────────────────────────

class PromoCode(Base):
    __tablename__ = "promo_codes"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    code = Column(String(50), unique=True, nullable=False, index=True)  # Upper-cased e.g. "WELCOME2026", "CAMPUSVIP"
    title = Column(String(100), nullable=False)
    description = Column(String(255), nullable=True)

    # Multi-reward payload combinations accounted for atomically
    reward_coins = Column(Integer, default=0, nullable=False)
    reward_ai_credits = Column(Integer, default=0, nullable=False)
    reward_trial_days = Column(Integer, default=0, nullable=False)
    reward_badge_slug = Column(String(50), nullable=True)
    reward_pack_ids = Column(JSON, nullable=True)  # List of pack IDs or slugs

    # Optional University / Campus Scoping
    scoped_university = Column(String(150), nullable=True, index=True)

    # Optional Ambassador Attribution
    ambassador_id = Column(UUID(as_uuid=True), ForeignKey("user.id", ondelete="SET NULL"), nullable=True, index=True)
    ambassador_coin_reward = Column(Integer, default=0, nullable=False)

    # Limits and Lifecycle
    max_uses = Column(Integer, nullable=True)  # None = Unlimited
    uses_count = Column(Integer, default=0, nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=True)
    is_active = Column(Boolean, default=True, nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    ambassador = relationship("User", foreign_keys=[ambassador_id], backref="attributed_promo_codes")
    redemptions = relationship("PromoCodeRedemption", back_populates="promo_code", cascade="all, delete-orphan")


class PromoCodeRedemption(Base):
    __tablename__ = "promo_code_redemptions"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    promo_code_id = Column(UUID(as_uuid=True), ForeignKey("promo_codes.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(UUID(as_uuid=True), ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True)
    redeemed_at = Column(DateTime(timezone=True), server_default=func.now())
    rewards_granted = Column(JSON, nullable=False)

    promo_code = relationship("PromoCode", back_populates="redemptions")
    user = relationship("User", backref="promo_redemptions")

    __table_args__ = (
        UniqueConstraint("promo_code_id", "user_id", name="uq_user_promo_redemption"),
    )


class MemberBadge(Base):
    __tablename__ = "member_badges"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    slug = Column(String(50), unique=True, nullable=False, index=True)
    name = Column(String(100), nullable=False)
    description = Column(String(255), nullable=True)
    icon = Column(String(50), default="STAR_ROUNDED", nullable=False)
    color_hex = Column(String(20), default="#4CAF50", nullable=False)
    gradient_start = Column(String(20), default="#2E7D32", nullable=True)
    gradient_end = Column(String(20), default="#1B5E20", nullable=True)
    is_automated = Column(Boolean, default=False, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class UserBadge(Base):
    __tablename__ = "user_badges"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    user_id = Column(UUID(as_uuid=True), ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True)
    badge_id = Column(UUID(as_uuid=True), ForeignKey("member_badges.id", ondelete="CASCADE"), nullable=False, index=True)
    is_primary = Column(Boolean, default=False, nullable=False, index=True)
    awarded_at = Column(DateTime(timezone=True), server_default=func.now())

    user = relationship("User", backref="user_badges")
    badge = relationship("MemberBadge")

    __table_args__ = (
        UniqueConstraint("user_id", "badge_id", name="uq_user_badge"),
    )


class CampusAmbassador(Base):
    __tablename__ = "campus_ambassadors"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    user_id = Column(UUID(as_uuid=True), ForeignKey("user.id", ondelete="SET NULL"), nullable=True, index=True)
    email = Column(String, unique=True, nullable=False, index=True)
    university = Column(String, nullable=False, index=True)
    status = Column(String(30), default="invited", nullable=False, index=True)  # "invited", "active", "declined", "suspended"
    invite_token = Column(String(64), unique=True, nullable=False, index=True)
    assigned_promo_code_id = Column(UUID(as_uuid=True), ForeignKey("promo_codes.id", ondelete="SET NULL"), nullable=True)
    invited_at = Column(DateTime(timezone=True), server_default=func.now())
    accepted_at = Column(DateTime(timezone=True), nullable=True)
    notes = Column(String(255), nullable=True)

    user = relationship("User", backref="ambassador_profile")
    promo_code = relationship("PromoCode")


class CampusAmbassadorApplication(Base):
    __tablename__ = "campus_ambassador_applications"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    full_name = Column(String(150), nullable=False)
    email = Column(String, nullable=False, index=True)
    university = Column(String, nullable=False, index=True)
    department = Column(String(150), nullable=False)
    level = Column(String(50), nullable=False)
    phone = Column(String(50), nullable=True)
    notes = Column(Text, nullable=True)
    status = Column(String(30), default="pending", nullable=False, index=True)  # "pending", "approved", "rejected"
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    reviewed_at = Column(DateTime(timezone=True), nullable=True)
    reviewed_by = Column(UUID(as_uuid=True), ForeignKey("user.id", ondelete="SET NULL"), nullable=True)

    reviewer = relationship("User", foreign_keys=[reviewed_by])


# =========================================================================
# COURSE SPACES (ASYNC COURSE HUBS, RESOURCE VAULTS, DRILLS & SESSIONS)
# =========================================================================

class CourseSpace(Base):
    __tablename__ = "course_spaces"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    name = Column(String(255), nullable=False)
    description = Column(Text, nullable=True)
    code = Column(String(32), unique=True, nullable=False, index=True)  # e.g., "SPACE-9K2L4P"
    is_open = Column(Boolean, default=False, nullable=False)            # True: public 1-click enroll, False: code required
    banner_url = Column(String, nullable=True)
    organisation_id = Column(UUID(as_uuid=True), ForeignKey("Organisations.id", ondelete="SET NULL"), nullable=True, index=True)
    created_by = Column(UUID(as_uuid=True), ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    # Relationships
    creator = relationship("User", foreign_keys=[created_by], backref="created_course_spaces")
    organisation = relationship("Organisation", backref="course_spaces")
    members = relationship("CourseSpaceMember", back_populates="space", cascade="all, delete-orphan")
    courses = relationship("CourseSpaceCourse", back_populates="space", cascade="all, delete-orphan", order_by="CourseSpaceCourse.order_index")
    materials = relationship("CourseSpaceMaterial", back_populates="space", cascade="all, delete-orphan", order_by="desc(CourseSpaceMaterial.created_at)")
    quizzes = relationship("CourseSpaceQuiz", back_populates="space", cascade="all, delete-orphan", order_by="CourseSpaceQuiz.created_at")
    sessions = relationship("CourseSpaceSession", back_populates="space", cascade="all, delete-orphan", order_by="CourseSpaceSession.start_time")


class CourseSpaceMember(Base):
    __tablename__ = "course_space_members"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    space_id = Column(UUID(as_uuid=True), ForeignKey("course_spaces.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(UUID(as_uuid=True), ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True)
    role = Column(String(32), default="student", nullable=False)  # "tutor", "student", "manager"
    joined_at = Column(DateTime(timezone=True), server_default=func.now())

    space = relationship("CourseSpace", back_populates="members")
    user = relationship("User", backref="course_space_memberships")

    __table_args__ = (
        UniqueConstraint("space_id", "user_id", name="uq_space_member"),
        Index("ix_space_members_user", "user_id", "space_id"),
    )


class CourseSpaceCourse(Base):
    __tablename__ = "course_space_courses"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    space_id = Column(UUID(as_uuid=True), ForeignKey("course_spaces.id", ondelete="CASCADE"), nullable=False, index=True)
    course_id = Column(UUID(as_uuid=True), ForeignKey("courses.id", ondelete="CASCADE"), nullable=False, index=True)
    order_index = Column(Integer, default=0, nullable=False)
    added_at = Column(DateTime(timezone=True), server_default=func.now())

    space = relationship("CourseSpace", back_populates="courses")
    course = relationship("Course", backref="space_associations")

    __table_args__ = (
        UniqueConstraint("space_id", "course_id", name="uq_space_course"),
        Index("ix_space_courses_space_course", "space_id", "course_id"),
    )


class CourseSpaceMaterial(Base):
    __tablename__ = "course_space_materials"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    space_id = Column(UUID(as_uuid=True), ForeignKey("course_spaces.id", ondelete="CASCADE"), nullable=False, index=True)
    course_id = Column(UUID(as_uuid=True), ForeignKey("courses.id", ondelete="CASCADE"), nullable=False, index=True)
    module_id = Column(UUID(as_uuid=True), ForeignKey("modules.id", ondelete="SET NULL"), nullable=True, index=True)
    title = Column(String(255), nullable=False)
    description = Column(Text, nullable=True)
    file_url = Column(String, nullable=False)
    file_name = Column(String(255), nullable=False)
    file_size_bytes = Column(BigInteger, default=0)
    mime_type = Column(String(100), nullable=True)
    uploaded_by = Column(UUID(as_uuid=True), ForeignKey("user.id", ondelete="SET NULL"), nullable=True)
    download_count = Column(Integer, default=0)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)

    space = relationship("CourseSpace", back_populates="materials")
    course = relationship("Course")
    module = relationship("Module")
    uploader = relationship("User", foreign_keys=[uploaded_by])

    __table_args__ = (
        Index("ix_space_materials_course", "space_id", "course_id"),
    )


class CourseSpaceQuiz(Base):
    __tablename__ = "course_space_quizzes"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    space_id = Column(UUID(as_uuid=True), ForeignKey("course_spaces.id", ondelete="CASCADE"), nullable=False, index=True)
    course_id = Column(UUID(as_uuid=True), ForeignKey("courses.id", ondelete="CASCADE"), nullable=False, index=True)
    module_id = Column(UUID(as_uuid=True), ForeignKey("modules.id", ondelete="SET NULL"), nullable=True, index=True)
    title = Column(String(255), nullable=False)
    description = Column(Text, nullable=True)
    time_limit_minutes = Column(Integer, default=0)  # 0 = untimed practice drill
    passing_score_percentage = Column(Float, default=70.0)
    questions = Column(JSONB, nullable=False)  # [{id, question_text, scenario_text, options: [...], correct_index: int, explanation: str, points: float}]
    created_by = Column(UUID(as_uuid=True), ForeignKey("user.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    space = relationship("CourseSpace", back_populates="quizzes")
    course = relationship("Course")
    module = relationship("Module")
    creator = relationship("User", foreign_keys=[created_by])
    attempts = relationship("CourseSpaceQuizAttempt", back_populates="quiz", cascade="all, delete-orphan")

    __table_args__ = (
        Index("ix_space_quizzes_course_module", "space_id", "course_id", "module_id"),
    )


class CourseSpaceQuizAttempt(Base):
    __tablename__ = "course_space_quiz_attempts"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    quiz_id = Column(UUID(as_uuid=True), ForeignKey("course_space_quizzes.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(UUID(as_uuid=True), ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True)
    score = Column(Float, default=0.0)
    max_score = Column(Float, default=0.0)
    percentage = Column(Float, default=0.0)
    passed = Column(Boolean, default=False)
    answers = Column(JSONB, nullable=True)  # [{question_id, chosen_index, is_correct, explanation}]
    duration_seconds = Column(Integer, default=0)
    completed_at = Column(DateTime(timezone=True), server_default=func.now())

    quiz = relationship("CourseSpaceQuiz", back_populates="attempts")
    user = relationship("User", backref="space_quiz_attempts")

    __table_args__ = (
        Index("ix_space_quiz_attempts_user", "user_id", "quiz_id"),
    )


class CourseSpaceSession(Base):
    __tablename__ = "course_space_sessions"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    space_id = Column(UUID(as_uuid=True), ForeignKey("course_spaces.id", ondelete="CASCADE"), nullable=False, index=True)
    course_id = Column(UUID(as_uuid=True), ForeignKey("courses.id", ondelete="CASCADE"), nullable=True, index=True)
    title = Column(String(255), nullable=False)
    description = Column(Text, nullable=True)
    meeting_link = Column(String(1024), nullable=False)
    start_time = Column(DateTime(timezone=True), nullable=False, index=True)
    duration_minutes = Column(Integer, default=60, nullable=False)
    created_by = Column(UUID(as_uuid=True), ForeignKey("user.id", ondelete="SET NULL"), nullable=True)
    is_cancelled = Column(Boolean, default=False, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    space = relationship("CourseSpace", back_populates="sessions")
    course = relationship("Course")
    creator = relationship("User", foreign_keys=[created_by])

    __table_args__ = (
        Index("ix_space_sessions_time", "space_id", "start_time"),
    )





