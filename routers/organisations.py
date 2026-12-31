from datetime import timedelta
from http.client import HTTPException

from fastapi import *
from pytz import timezone
from schemas import *
from database import get_db,Settings
from sqlalchemy.orm import Session, joinedload
from sqlalchemy import or_, select,func
import models
from services import utils, auth
from typing import List
import base64
from services.bunny_service import upload_bytes_to_bunny
import uuid
from html import escape
from services.email_service import send_email
router = APIRouter(prefix="/organisations")

DEFAULT_ORG_ID = "584b537e-6521-4852-a7e4-18f6c095126d"
@router.post('/create')
async def create_org(payload: orgbase, user= Depends(auth.get_current_user), db:Session = Depends(get_db)):
    
    # 1. Check Uniqueness First (Fail fast before doing any work)
    if db.query(models.Organisation).filter(models.Organisation.name == payload.name).first():
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Organisation name already exists, choose another one")
    
    if db.query(models.Organisation).filter(models.Organisation.email == payload.email).first():
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Email is associated with another Organisation")

    # 2. Prepare the database model
    # We use exclude=() so Pydantic doesn't try to pass "logo_bytes" into the SQLAlchemy model!
    org_data = payload.model_dump(exclude={"logo_bytes", "logo_filename"})
    org_data['owner_id'] = user.id  
    
    # 3. Create and save the base Organization
    org = models.Organisation(**org_data)
    db.add(org)
    db.commit()
    db.refresh(org) # This assigns org.id from PostgreSQL

    # 4. Handle the Logo Upload (Only if the user provided one)
    if payload.logo_bytes and payload.logo_filename:
        try:
            # Decode the Base64 string back into raw bytes for Bunny.net
            raw_image_bytes = base64.b64decode(payload.logo_bytes)
            
            # Sanitize the filename and define the folder
            file_extension = payload.logo_filename.split(".")[-1]
            safe_filename = f"logo_{uuid.uuid4().hex}.{file_extension}"
            folder_path = f"logos/{org.id}"

            # Upload to Bunny.net
            cdn_url = await upload_bytes_to_bunny(raw_image_bytes, safe_filename, folder_path)
            
            # Update the organization with the new CDN URL
            org.logo = cdn_url
            db.commit()
            db.refresh(org)
            
        except Exception as e:
            # If the image upload fails, the organization is still safely created!
            # We just print the error and return the org without a logo.
            print(f"Warning: Org created, but logo upload failed: {str(e)}")

    # 5. Return the final organization
    return org
    
@router.get('/me')
async def get_user_organisation(user= Depends(auth.get_current_user), db:Session = Depends(get_db)):
    try:
        org = db.query(models.Organisation).filter(models.Organisation.owner_id == user.id).first()
        
        # Exact Error: 404 if the user hasn't created an organization yet
        if not org:
            return None

        # 1. Calculate your stats (Implementation unchanged)
        member_count = db.query(models.OrganisationMember).filter(
            models.OrganisationMember.organisation_id == org.id
        ).count()

        course_count = db.query(models.Course).filter(
            models.Course.org_id == org.id
        ).count()

        staff_count = db.query(models.User).join(
            models.OrganisationMember, models.User.id == models.OrganisationMember.user_id
        ).filter(
            models.OrganisationMember.organisation_id == org.id,
            models.User.role == Roles.TEACHER 
        ).count()
        
        student_count = db.query(models.User).join(
            models.OrganisationMember, models.User.id == models.OrganisationMember.user_id
        ).filter(
            models.OrganisationMember.organisation_id == org.id,
            models.User.role == Roles.STUDENT 
        ).count()

        # 2. Extract the base organization data (Implementation unchanged)
        org_data = {column.name: getattr(org, column.name) for column in org.__table__.columns}

        # 3. Inject the stats (Implementation unchanged)
        org_data["members"] = member_count
        org_data["courses"] = course_count
        org_data["staff"] = staff_count
        org_data["students"] = student_count

        # 4. Extract Plan data & evaluated subscription lifecycle status
        from services.org_subscription_service import get_effective_org_plan
        effective_plan, sub_status, is_expired, days_rem = get_effective_org_plan(org, db)
        if effective_plan:
            org_data["plan"] = {column.name: getattr(effective_plan, column.name) for column in effective_plan.__table__.columns}
        else:
            org_data["plan"] = None
        org_data["subscription_status"] = sub_status
        org_data["is_expired"] = is_expired
        org_data["days_remaining"] = days_rem

        return org_data

    # --- ROBUST ERROR HANDLING ---

    except HTTPException:
        # If it's our 404 from above, let it pass through normally
        raise

    except Exception as e:
        # Exact Error: 500 Catch-all for any Python/dict comprehension crashes
        print(f"Unexpected Error in /me: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An unexpected error occurred while processing your request."
        )

# Make sure your models file is imported properly

@router.get('/members', response_model= List[MemberResponse])
async def get_organisation_members(
    id: str = Query(...), 
    students: bool = Query(False, description="Filter to show students"),
    teachers: bool = Query(False, description="Filter to show teachers"),
    user = Depends(auth.get_current_user), 
    db: Session = Depends(get_db)
):
    # 1. Ensure the organisation exists
    org = db.query(models.Organisation).filter(models.Organisation.id == id).first()
    if not org:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Organisation not found")

    # 2. Base query: Start with Users, but JOIN the OrganisationMember table 
    # so we can filter based on the connection
    query = db.query(models.User).join(
        models.OrganisationMember, 
        models.User.id == models.OrganisationMember.user_id
    ).filter(
        models.OrganisationMember.organisation_id == id
    )

    # 3. Build the role filter list based on the query parameters
    target_roles = []
    if students:
        target_roles.append("student")
    if teachers:
        target_roles.append("teacher")

    # 4. If any roles were requested, apply the filter to the association table's role column
    if target_roles:
        query = query.filter(models.OrganisationMember.role.in_(target_roles))

    # 5. Execute and return the list of User objects
    return query.all()

@router.get('/courses')
async def get_organisation_courses(
    id: UUID = Query(...),
    teacher_id: UUID | None = Query(None),
    is_freelance: bool | None = Query(
        None,
        description="True = only freelance-pool courses. False = only genuine org-assigned "
                    "courses. None = no filter on this field (admins get everything by default)."
    ),
    user=Depends(auth.get_current_user),
    db: Session = Depends(get_db)
):
    org = db.query(models.Organisation).filter(models.Organisation.id == id).first()
    if not org:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Organisation not found")
 
    user_role = getattr(user, "role", None)
    user_role = user_role.value if hasattr(user_role, "value") else user_role
    user_role = (user_role or "").upper()
 
    if user_role in ("TEACHER", "INSTRUCTOR"):
        # The per-teacher lockdown only ever applies to the freelance pool,
        # and only when the caller is actually asking for the freelance view.
        # A teacher browsing their real "My Orgs" list passes is_freelance=False
        # and gets the normal, unrestricted, shared org course list — even if
        # that org happens to be DEFAULT_ORG_ID.
        if id == DEFAULT_ORG_ID and is_freelance is True:
            teacher_id = user.id
    elif user_role in ("ADMIN", "OWNER"):
        # NOTE: assumes `user` administers org `id` (orgs are 1-admin-per-org).
        pass
    else:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized to view organisation courses")
 
    enrollment_counts = (
        db.query(
            models.Enrollment.course_id,
            func.count(models.Enrollment.student_id).label('student_count')
        )
        .group_by(models.Enrollment.course_id)
        .subquery()
    )
 
    query = (
        db.query(
            models.Course,
            func.coalesce(enrollment_counts.c.student_count, 0).label("total_students")
        )
        .outerjoin(enrollment_counts, models.Course.id == enrollment_counts.c.course_id)
        .filter(models.Course.org_id == id)
    )
 
    if teacher_id is not None:
        query = query.filter(models.Course.teacher_id == teacher_id)
 
    if is_freelance is not None:
        query = query.filter(models.Course.is_freelance == is_freelance)
 
    results = query.all()
 
    courses_with_counts = []
    for course, count in results:
        course.total_students = count
        try:
            course.total_modules = len(course.modules) if course.modules else 0
        except Exception:
            pass
        courses_with_counts.append(course)

    return courses_with_counts

@router.post("/{org_id}/join")
def join_organization(
    org_id: UUID, 
    user_id: UUID= Query(...),
    db: Session = Depends(get_db), 
    
):
    """Adds the current user to a specific organization."""
    
    # 1. Verify the Organization actually exists
    org = db.query(models.Organisation).filter(models.Organisation.id == org_id).first()
    if not org:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, 
            detail="Organization not found."
        )

    # Prevent owner from adding themselves as a regular member
    if org.owner_id == user_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="You are the owner of this organization and cannot add yourself as a regular member."
        )

    # 2. Prevent Duplicate Memberships
    existing_membership = db.query(models.OrganisationMember).filter(
        models.OrganisationMember.organisation_id == org_id,
        models.OrganisationMember.user_id == user_id
    ).first()
    
    if existing_membership:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, 
            detail="You are already a member of this organization."
        )
    user = db.query(models.User).filter(models.User.id == user_id).first()
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, 
            detail="User not found."
        )
    # 3. Create the Membership (respecting Teacher vs Student role accurately)
    raw_role = getattr(user.role, "value", user.role)
    member_role = str(raw_role or "student").strip().lower()
    if member_role not in ("student", "teacher"):
        member_role = "student"

    new_member = models.OrganisationMember(
        organisation_id=org_id,
        user_id=user_id,
        role=member_role,
    )
    
    db.add(new_member)
    db.commit()
    
    return {
        "status": "success", 
        "message": f"Successfully joined {org.name}."
    }
@router.post("/invite")
async def send_organisation_invite(
    request: InviteCreateRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user= Depends(auth.get_current_user)
):
    # 1. Verify the org exists
    org = db.query(models.Organisation).filter(models.Organisation.id == request.organisation_id).first()
    if not org:
        raise HTTPException(status_code=404, detail="Organisation not found")
        
    # Verify current_user has permission (must be owner or an admin of this org)
    if org.owner_id != current_user.id:
        admin_member = db.query(models.OrganisationMember).filter(
            models.OrganisationMember.organisation_id == org.id,
            models.OrganisationMember.user_id == current_user.id,
            models.OrganisationMember.role == "admin"
        ).first()
        if not admin_member:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You do not have permission to invite members to this organisation.")

    target_email_clean = request.target_email.lower().strip()

    # Verify organization member quota before creating invite
    from services.org_subscription_service import check_org_member_limit_allowed
    check_org_member_limit_allowed(org.id, db, incoming_count=1)

    # Edge case 1: Admin inviting themselves
    if target_email_clean == current_user.email.lower().strip():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="You cannot invite yourself to an organization you already manage.")

    # Edge case 2: Inviting the organization owner
    owner = db.query(models.User).filter(models.User.id == org.owner_id).first()
    if owner and owner.email.lower().strip() == target_email_clean:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="The organization owner is already part of the organization.")

    # Edge case 3: Inviting someone who is ALREADY an active member of this organization
    target_user = db.query(models.User).filter(func.lower(models.User.email) == target_email_clean).first()
    if target_user:
        existing_member = db.query(models.OrganisationMember).filter(
            models.OrganisationMember.organisation_id == org.id,
            models.OrganisationMember.user_id == target_user.id
        ).first()
        if existing_member:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"User with email '{request.target_email}' is already a member of this organization.")

    # Edge case 4: Active pending invitation already exists for this email
    existing_invite = db.query(models.Invitations).filter(
        models.Invitations.organisation_id == org.id,
        func.lower(models.Invitations.target_email) == target_email_clean,
        models.Invitations.uses_left > 0,
        models.Invitations.expires_at > datetime.now(timezone('UTC'))
    ).first()
    if existing_invite:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"An active invitation has already been sent to '{request.target_email}'.")
    
    # 2. Create the Invitation record
    new_invite = models.Invitations(
        target_email=request.target_email,
        organisation_id=request.organisation_id,
        uses_left=1, # Single-use for a direct email
        expires_at=datetime.now(timezone('UTC')) + timedelta(days=7), # Expires in 7 days
        created_by=current_user.id,
        role=request.role # Preserve the intended role so process-invite can honor it later
    )
    
    db.add(new_invite)
    db.commit()
    db.refresh(new_invite)
    
    # 3. Construct the link to the web portal invite handler
    frontend_link = f"https://learn.nu-age.com.ng/accept-invite/{new_invite.id}"
    
    # 4. Trigger background email sending
    background_tasks.add_task(send_organisation_invite_email, request.target_email, frontend_link, org.name, request.role)
    
    return {"message": "Invite sent successfully", "token": new_invite.id}

def send_organisation_invite_email(email: str, invite_link: str, org_name: str, role: str = "student"):
    subject = f"You're invited to join {org_name} on Nu Age 🚀"  # plain text, so use the raw name
    org_name = escape(org_name)  # user-controlled, so escape before it goes into the HTML
    role = escape(role)
    html_content = f"""
    <!DOCTYPE html>
    <html lang="en">
    <head>
      <meta charset="UTF-8" />
      <meta name="viewport" content="width=device-width, initial-scale=1.0" />
      <meta http-equiv="X-UA-Compatible" content="IE=edge" />
      <title>You've been invited to {org_name}</title>
      <style>
        * {{ margin: 0; padding: 0; box-sizing: border-box; }}
        body, table, td, a {{ -webkit-text-size-adjust: 100%; -ms-text-size-adjust: 100%; }}
        table, td {{ mso-table-lspace: 0pt; mso-table-rspace: 0pt; }}
        img {{ -ms-interpolation-mode: bicubic; border: 0; outline: none; text-decoration: none; }}
        body {{ background-color: #F2F7F1; font-family: Georgia, 'Times New Roman', serif; }}

        .email-wrapper {{ background-color: #F2F7F1; padding: 40px 16px; }}

        .email-card {{
          background-color: #ffffff;
          max-width: 620px;
          margin: 0 auto;
          border-radius: 12px;
          overflow: hidden;
          box-shadow: 0 4px 28px rgba(55,191,19,0.10), 0 1px 6px rgba(0,0,0,0.06);
        }}

        /* BANNER */
        .banner {{
          width: 100%;
          height: 140px;
          overflow: hidden;
          display: block;
        }}
        .banner img {{
          width: 100%;
          max-width: 620px;
          height: 140px;
          object-fit: cover;
          object-position: center center;
          display: block;
        }}

        /* HEADER STRIP */
        .header-strip {{
          background-color: #37BF13;
          padding: 14px 40px;
          text-align: center;
        }}
        .header-strip p {{
          color: #ffffff;
          font-family: 'Courier New', Courier, monospace;
          font-size: 11px;
          letter-spacing: 3px;
          text-transform: uppercase;
          opacity: 0.92;
        }}

        /* BODY */
        .email-body {{ padding: 40px 44px 36px; }}

        .greeting {{
          font-family: Georgia, serif;
          font-size: 24px;
          font-weight: normal;
          color: #111A0F;
          margin-bottom: 6px;
          line-height: 1.3;
        }}
        .greeting span {{ color: #37BF13; }}

        .divider {{
          width: 48px;
          height: 3px;
          background-color: #37BF13;
          margin: 16px 0 24px;
          border-radius: 2px;
        }}

        .body-text {{
          font-family: Georgia, serif;
          font-size: 15px;
          color: #374151;
          line-height: 1.8;
          margin-bottom: 16px;
        }}

        /* MAIN BUTTON */
        .btn-wrap {{ text-align: center; margin: 32px 0; }}
        .btn-primary {{
          display: inline-block;
          background-color: #37BF13;
          color: #ffffff !important;
          text-decoration: none;
          font-family: Georgia, serif;
          font-size: 16px;
          font-weight: bold;
          padding: 14px 36px;
          border-radius: 8px;
          letter-spacing: 0.5px;
          box-shadow: 0 4px 12px rgba(55,191,19,0.2);
        }}

        /* SIGNATURE */
        .signature {{
          margin-top: 32px;
          padding-top: 24px;
          border-top: 1px solid #E3EEE1;
        }}
        .signature .sign-name {{
          font-family: Georgia, serif;
          font-size: 16px;
          color: #111A0F;
          font-weight: bold;
        }}
        .signature .sign-role {{
          font-family: 'Courier New', Courier, monospace;
          font-size: 11px;
          letter-spacing: 1.5px;
          text-transform: uppercase;
          color: #37BF13;
          margin-top: 4px;
        }}

        /* FOOTER */
        .email-footer {{
          background-color: #111A0F;
          padding: 20px 44px;
          text-align: center;
        }}
        .email-footer p {{
          font-family: 'Courier New', Courier, monospace;
          font-size: 11px;
          color: #5A7A56;
          letter-spacing: 1px;
          line-height: 1.7;
        }}
        .email-footer a {{
          color: #37BF13;
          text-decoration: none;
        }}

        /* MOBILE */
        @media only screen and (max-width: 480px) {{
          .email-body {{ padding: 28px 24px 24px; }}
          .email-footer {{ padding: 16px 24px; }}
          .header-strip {{ padding: 12px 24px; }}
          .greeting {{ font-size: 20px; }}
        }}
      </style>
    </head>
    <body>
      <div class="email-wrapper">
        <div class="email-card">

          <div class="banner">
            <img src="https://learn.nu-age.com.ng/og-preview.jpg" alt="Nu Age Banner" />
          </div>

          <div class="header-strip">
            <p>Action Required &nbsp;&bull;&nbsp; Organization Invite</p>
          </div>

          <div class="email-body">

            <h1 class="greeting">You've been invited!</h1>
            <div class="divider"></div>

            <p class="body-text">Hi there,</p>
            <p class="body-text">You have been invited to join <strong>{org_name}</strong> on Nu Age as a <strong>{role}</strong>.</p>
            <p class="body-text">Nu Age is built to give you access to high-quality, practical learning without burning through your data. Click the button below to accept your invitation and set up your account.</p>

            <div class="btn-wrap">
              <a href="{invite_link}" class="btn-primary">Accept Invitation</a>
            </div>
            
            <p class="body-text" style="font-size: 13px; color: #6b7280; margin-top: -10px;">
              If the button doesn't work, copy and paste this link into your browser:<br>
              <span style="word-break: break-all; color: #37BF13;">{invite_link}</span>
            </p>

            <div class="signature">
              <div class="sign-name">Tobi</div>
              <div class="sign-role">The Nu Age Team</div>
            </div>

          </div>

          <div class="email-footer">
            <p>© 2026 Nu Age &nbsp;&bull;&nbsp; You received this because you were invited to join {org_name}.<br>
            Questions? <a href="#">Reply directly to this email.</a></p>
          </div>

        </div>
      </div>
    </body>
    </html>
    """

    result = send_email(email, subject, html_content)
    if result:
        provider, msg_id = result
        print(f"Invite sent to {email} for {org_name} via {provider} (id={msg_id})")
    else:
        print(f"Failed to send invite email to {email}: all providers failed")

class JoinProcessRequest(BaseModel):
    token: UUID

@router.post("/process-invite")
async def process_invitation_join(
    request: JoinProcessRequest,
    db: Session = Depends(get_db)
):
    # 1. Fetch and validate the token
    invite = db.query(models.Invitations).filter(models.Invitations.id == request.token).first()
    
    if not invite:
        raise HTTPException(status_code=404, detail="Invalid invitation token.")
        
    if invite.expires_at < datetime.now(timezone('UTC')):
        raise HTTPException(status_code=400, detail="This invitation has expired.")

    # Fetch organisation details for richer response
    org = db.query(models.Organisation).filter(models.Organisation.id == invite.organisation_id).first()
    org_name = org.name if org else "the organisation"
    org_logo = org.logo if org else None

    # 2. Check if the targeted email is already registered
    user = db.query(models.User).filter(models.User.email == invite.target_email).first()
    
    # Check if the user is the owner or ALREADY an organisation member (idempotency safeguard)
    if user:
        if org and org.owner_id == user.id:
            return {
                "status": "already_member",
                "org_name": org_name,
                "org_logo": org_logo,
                "email": invite.target_email,
                "message": f"You are the owner of {org_name}."
            }

        existing_member = db.query(models.OrganisationMember).filter(
            models.OrganisationMember.user_id == user.id,
            models.OrganisationMember.organisation_id == invite.organisation_id
        ).first()
        
        if existing_member:
            return {
                "status": "already_member",
                "org_name": org_name,
                "org_logo": org_logo,
                "email": invite.target_email,
                "message": f"User is already a member of {org_name}."
            }

    # Only check uses_left if the user is NOT already a member
    if invite.uses_left <= 0:
        raise HTTPException(status_code=400, detail="This invitation has already been used.")

    # Verify organization member quota before adding member
    from services.org_subscription_service import check_org_member_limit_allowed
    check_org_member_limit_allowed(invite.organisation_id, db, incoming_count=1)

    # --- SCENARIO B: User is NOT on the platform ---
    if not user:
        return {
            "status": "needs_signup",
            "email": invite.target_email,
            "org_id": str(invite.organisation_id),
            "org_name": org_name,
            "org_logo": org_logo,
            "message": f"User not found. Please sign up to join {org_name}."
        }
        
    # --- SCENARIO A: User IS on the platform, adding to org ---
    try:
        invite_role = str(getattr(invite, "role", None) or "student").lower()

        new_member = models.OrganisationMember(
            user_id=user.id,
            organisation_id=invite.organisation_id,
            role=invite_role.lower()
        )
        db.add(new_member)
        
        invite.uses_left -= 1
        db.commit()
        
        return {
            "status": "success",
            "org_name": org_name,
            "org_logo": org_logo,
            "email": invite.target_email,
            "message": f"User successfully added to {org_name}."
        }
        
    except Exception as e:
        db.rollback()
        # Concurrency safety: check if parallel request already added the membership
        recheck_member = db.query(models.OrganisationMember).filter(
            models.OrganisationMember.user_id == user.id,
            models.OrganisationMember.organisation_id == invite.organisation_id
        ).first()
        if recheck_member:
            return {
                "status": "already_member",
                "org_name": org_name,
                "org_logo": org_logo,
                "email": invite.target_email,
                "message": f"User is already a member of {org_name}."
            }
        raise HTTPException(status_code=500, detail="Failed to join organisation.")
@router.get("/{org_id}/invitations/pending")
async def get_pending_invitations(
    org_id: UUID,
    db: Session = Depends(get_db),
    current_user = Depends(auth.get_current_user)
):
    # 1. Verify the organization exists (and optionally check if current_user is an admin)
    org = db.query(models.Organisation).filter(models.Organisation.id == org_id).first()
    if not org:
        raise HTTPException(status_code=404, detail="Organisation not found")

    # 2. Query for active invitations
    now = datetime.now(timezone('UTC'))
    pending_invites = db.query(models.Invitations).filter(
        models.Invitations.organisation_id == org_id,
        models.Invitations.uses_left > 0,
        models.Invitations.expires_at > now
    ).all()

    # 3. Format the response to match your exact UI requirements
    result = []
    for inv in pending_invites:
        # Check if the role attribute exists, otherwise default to "STUDENT"
        role_value = getattr(inv, 'role', 'STUDENT').upper()
        
        result.append({
            "id": str(inv.id),
            # If target_email is null (like for a bulk WhatsApp link), return a fallback string
            "email": inv.target_email if inv.target_email else "Bulk Group Link",
            "role": role_value,
            "sent_at": inv.created_at.isoformat() if inv.created_at else now.isoformat()
        })

    return result


@router.delete("/invitations/{invite_id}/revoke")
async def revoke_invitation(
    invite_id: UUID,
    db: Session = Depends(get_db),
    current_user = Depends(auth.get_current_user)
):
    # 1. Find the invitation
    invite = db.query(models.Invitations).filter(models.Invitations.id == invite_id).first()
    
    if not invite:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, 
            detail="Invitation not found or already revoked."
        )
        
    # Optional Security: Ensure the current user actually owns the org this invite belongs to!
    # org = db.query(models.Organisation).filter(models.Organisation.id == invite.organisation_id).first()
    # if org.owner_id != current_user.id:
    #     raise HTTPException(status_code=403, detail="Not authorized to revoke this invite.")

    # 2. Nuke it from the database
    db.delete(invite)
    db.commit()
    
    return {"status": "success", "message": "Invitation successfully revoked."}

from sqlalchemy import func

@router.get('/joined')
async def get_joined_organisations(
    user = Depends(auth.get_current_user), 
    db: Session = Depends(get_db)
):
    """
    Returns a list of all organizations the current user is a member of,
    excluding any organizations they own.
    """
    rows = (
        db.query(models.Organisation, models.OrganisationMember.role)
        .options(joinedload(models.Organisation.plan))
        .join(
            models.OrganisationMember,
            models.Organisation.id == models.OrganisationMember.organisation_id,
        )
        .filter(
            models.OrganisationMember.user_id == user.id,
            models.Organisation.owner_id != user.id,  # Strictly exclude orgs they own
        )
        .all()
    )

    if not rows:
        return []

    joined_orgs = [r[0] for r in rows]
    my_roles = {r[0].id: str(r[1] or "student").lower() for r in rows}

    org_ids = [org.id for org in joined_orgs]

    # --- Aggregate member counts for all orgs in one query ---
    member_counts = dict(
        db.query(
            models.OrganisationMember.organisation_id,
            func.count(models.OrganisationMember.user_id)
        )
        .filter(models.OrganisationMember.organisation_id.in_(org_ids))
        .group_by(models.OrganisationMember.organisation_id)
        .all()
    )

    # --- Aggregate course counts for all orgs in one query ---
    course_counts = dict(
        db.query(
            models.Course.org_id,
            func.count(models.Course.id)
        )
        .filter(models.Course.org_id.in_(org_ids))
        .group_by(models.Course.org_id)
        .all()
    )

    # --- Aggregate staff (TEACHER) counts for all orgs in one query ---
    staff_counts = dict(
        db.query(
            models.OrganisationMember.organisation_id,
            func.count(models.User.id)
        )
        .join(models.User, models.User.id == models.OrganisationMember.user_id)
        .filter(
            models.OrganisationMember.organisation_id.in_(org_ids),
            models.User.role == Roles.TEACHER
        )
        .group_by(models.OrganisationMember.organisation_id)
        .all()
    )

    # --- Aggregate student counts for all orgs in one query ---
    student_counts = dict(
        db.query(
            models.OrganisationMember.organisation_id,
            func.count(models.User.id)
        )
        .join(models.User, models.User.id == models.OrganisationMember.user_id)
        .filter(
            models.OrganisationMember.organisation_id.in_(org_ids),
            models.User.role == Roles.STUDENT
        )
        .group_by(models.OrganisationMember.organisation_id)
        .all()
    )

    result = []
    for org in joined_orgs:
        org_data = {column.name: getattr(org, column.name) for column in org.__table__.columns}

        org_data["members"] = member_counts.get(org.id, 0)
        org_data["courses"] = course_counts.get(org.id, 0)
        org_data["staff"] = staff_counts.get(org.id, 0)
        org_data["students"] = student_counts.get(org.id, 0)
        org_data["my_role"] = my_roles.get(org.id, "student")
        org_data["role"] = my_roles.get(org.id, "student")
        if org.plan:
            org_data["plan"] = {
                "id": str(org.plan.id),
                "name": org.plan.name,
                "price": org.plan.price,
                "max_members": org.plan.max_members,
                "max_courses": org.plan.max_courses,
            }

        result.append(org_data)

    return result
    

@router.delete("/{org_id}/members/{user_id}")
@router.delete("/{org_id}/member/{user_id}/remove")
async def remove_member(
    org_id: UUID,
    user_id: UUID,
    user=Depends(auth.get_current_user),
    db: Session = Depends(get_db)
):
    # 1. Verify organisation exists
    org = db.query(models.Organisation).filter(models.Organisation.id == org_id).first()
    if not org:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Organisation not found."
        )

    # 2. Validate requesting user is admin/owner of this specific organisation
    if org.owner_id != user.id:
        admin_member = db.query(models.OrganisationMember).filter(
            models.OrganisationMember.organisation_id == org_id,
            models.OrganisationMember.user_id == user.id,
            models.OrganisationMember.role == "admin"
        ).first()
        if not admin_member:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, 
                detail="Not authorized to remove members from this organisation."
            )

    # 3. Prevent removing the owner
    if user_id == org.owner_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The organization owner cannot be removed."
        )

    # 4. Prevent self-removal through this endpoint
    if user_id == user.id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="You cannot remove yourself from the organisation."
        )

    # 5. Check if member exists in OrganisationMember
    member = db.query(models.OrganisationMember).filter(
        models.OrganisationMember.organisation_id == org_id,
        models.OrganisationMember.user_id == user_id
    ).first()

    if not member:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, 
            detail="User does not belong to this organisation."
        )

    db.delete(member)
    db.commit()

    return {
        "status": "success",
        "message": "Member removed successfully",
        "user_id": str(user_id)
    }


@router.get("/{course_id}/enrollments/org-students")
def get_org_students_with_enrollment_status(
    course_id: UUID,
    db: Session = Depends(get_db),
    current_user = Depends(auth.get_current_user)
):
    # 1. Find the org where current_user is the admin/owner
    org = db.query(models.Organisation).filter(
        models.Organisation.owner_id == current_user.id
    ).first()

    if not org:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not admin, cannot perform action"
        )

    # 2. Get all students in that org
    org_students = (
        db.query(models.User)
        .join(models.OrganisationMember, models.User.id == models.OrganisationMember.user_id)
        .filter(
            models.OrganisationMember.organisation_id == org.id,
            models.User.role == Roles.STUDENT
        )
        .all()
    )

    if not org_students:
        return {"students": []}

    # 3. Get enrollments for this course, keyed by student_id for quick lookup
    student_ids = [s.id for s in org_students]
    enrollments = (
        db.query(models.Enrollment)
        .filter(
            models.Enrollment.course_id == course_id,
            models.Enrollment.student_id.in_(student_ids)
        )
        .all()
    )
    enrollment_by_student = {e.student_id: e for e in enrollments}

    # 4. Build response shape
    students = []
    for user in org_students:
        enrollment = enrollment_by_student.get(user.id)
        students.append({
            "id": str(user.id),
            "first_name": user.first_name,
            "last_name": user.last_name,
            "email": user.email,
            "progress": enrollment.progress if enrollment else 0.0,
            "is_enrolled": enrollment is not None,
        })

    return {"students": students}


    

@router.get('/plans', response_model=List[OrgPlanResponse])
async def get_org_plans(user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """
    Returns available organisation plans from the PostgreSQL 'plans' table.
    Auto-heals any active StoreProduct(category='org_plan') missing a linked Plan row,
    and excludes plans whose linked StoreProduct has been deactivated by an admin.
    """
    store_org_plans = (
        db.query(models.StoreProduct)
        .filter(models.StoreProduct.category == "org_plan")
        .all()
    )
    dirty = False
    inactive_plan_ids = set()
    for sp in store_org_plans:
        if sp.is_active is False:
            if sp.plan_id:
                inactive_plan_ids.add(str(sp.plan_id))
            continue
        linked = None
        if sp.plan_id:
            try:
                linked = db.query(models.Plan).filter(models.Plan.id == uuid.UUID(str(sp.plan_id))).first()
            except ValueError:
                linked = None
        if not linked:
            linked = db.query(models.Plan).filter(models.Plan.name.ilike((sp.name or "").strip())).first()
        if not linked and sp.name:
            linked = models.Plan(
                name=sp.name.strip(),
                description=sp.description,
                price=sp.price or 0.0,
                max_members=sp.org_seats if (sp.org_seats and sp.org_seats > 0) else 50,
                max_courses=20,
                features=list(sp.features) if sp.features else [],
            )
            db.add(linked)
            db.flush()
            sp.plan_id = str(linked.id)
            dirty = True
        elif linked and str(sp.plan_id or "") != str(linked.id):
            sp.plan_id = str(linked.id)
            dirty = True
    if dirty:
        db.commit()

    plans = db.query(models.Plan).order_by(models.Plan.price.asc()).all()
    return [
        {
            "id": str(p.id),
            "name": p.name,
            "description": p.description,
            "price": p.price,
            "max_members": p.max_members,
            "max_courses": p.max_courses,
            "features": list(p.features) if p.features else [],
        }
        for p in plans
        if str(p.id) not in inactive_plan_ids
    ]


@router.patch('/{org_id}')
async def update_organisation(
    org_id: str,
    payload: OrgUpdatePayload,
    user=Depends(auth.get_current_user),
    db: Session = Depends(get_db),
):
    """
    Updates organization details: name, number, website, address, theme_color, and logo.
    Restricted to organization owner or platform admin.
    """
    try:
        org_uuid = uuid.UUID(org_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid organisation ID format.")

    org = db.query(models.Organisation).filter(models.Organisation.id == org_uuid).first()
    if not org:
        raise HTTPException(status_code=404, detail="Organisation not found.")

    is_owner = (org.owner_id == user.id) or (getattr(user, "is_superuser", False))
    if not is_owner:
        raise HTTPException(status_code=403, detail="Only the organization owner can edit workspace details.")

    if payload.name and payload.name.strip() and payload.name.strip() != org.name:
        existing = db.query(models.Organisation).filter(
            models.Organisation.name == payload.name.strip(),
            models.Organisation.id != org_uuid,
        ).first()
        if existing:
            raise HTTPException(status_code=409, detail="An organization with this name already exists.")
        org.name = payload.name.strip()

    if payload.number is not None:
        org.number = payload.number.strip()
    if payload.website is not None:
        org.website = payload.website.strip() or None
    if payload.address is not None:
        org.address = payload.address.strip()
    if payload.theme_color is not None:
        org.theme_color = payload.theme_color.strip()

    # Logo upload handling
    if payload.logo_bytes and payload.logo_filename:
        try:
            if isinstance(payload.logo_bytes, str):
                raw_bytes = base64.b64decode(payload.logo_bytes)
            else:
                raw_bytes = payload.logo_bytes
            ext = payload.logo_filename.split(".")[-1]
            safe_name = f"logo_{uuid.uuid4().hex}.{ext}"
            folder_path = f"logos/{org.id}"
            cdn_url = await upload_bytes_to_bunny(raw_bytes, safe_name, folder_path)
            org.logo = cdn_url
        except Exception as e:
            print(f"[update_organisation] Logo upload error: {e}")

    db.commit()
    db.refresh(org)

    org_data = {column.name: getattr(org, column.name) for column in org.__table__.columns}
    from services.org_subscription_service import get_effective_org_plan
    effective_plan, sub_status, is_expired, days_rem = get_effective_org_plan(org, db)
    if effective_plan:
        org_data["plan"] = {column.name: getattr(effective_plan, column.name) for column in effective_plan.__table__.columns}
    else:
        org_data["plan"] = None
    org_data["subscription_status"] = sub_status
    org_data["is_expired"] = is_expired
    org_data["days_remaining"] = days_rem

    return org_data


@router.patch('/{org_id}/members/{user_id}/role')
async def update_member_role(
    org_id: str,
    user_id: str,
    payload: MemberRoleUpdate,
    user=Depends(auth.get_current_user),
    db: Session = Depends(get_db),
):
    """
    Updates the role of an enrolled organization member (e.g. STUDENT, TEACHER, STAFF).
    """
    try:
        org_uuid = uuid.UUID(org_id)
        target_uid = uuid.UUID(user_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid UUID format.")

    org = db.query(models.Organisation).filter(models.Organisation.id == org_uuid).first()
    if not org:
        raise HTTPException(status_code=404, detail="Organisation not found.")

    is_admin = (org.owner_id == user.id) or (getattr(user, "is_superuser", False))
    if not is_admin:
        raise HTTPException(status_code=403, detail="Not authorized to manage organization members.")

    if target_uid == org.owner_id:
        raise HTTPException(status_code=400, detail="Cannot alter the organization owner's role.")

    member_rel = db.query(models.OrganisationMember).filter(
        models.OrganisationMember.organisation_id == org_uuid,
        models.OrganisationMember.user_id == target_uid,
    ).first()

    if not member_rel:
        raise HTTPException(status_code=404, detail="Member not found in this organization.")

    new_role = payload.role.strip().lower()
    if new_role not in ("student", "teacher", "staff", "admin", "instructor"):
        raise HTTPException(status_code=400, detail="Invalid role specified.")

    member_rel.role = new_role
    db.commit()

    return {"status": "success", "user_id": str(target_uid), "role": new_role.upper()}
