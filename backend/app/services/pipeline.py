"""AICTE Approval Workflow Pipeline Service.

Core Philosophy:
"Officers decide. Tracenza routes, reminds, flags, and records. It never approves or rejects."

The pipeline coordinates the 4 statutory stages defined by the AICTE Approval Process Handbook (APH):
1. SCRUTINY: Initial eligibility, document completeness, and deterministic APH norm checks.
2. EVC: Expert Visiting Committee physical/virtual campus inspection.
3. SAC_SHC: Standing Appeals Committee / Standing Hearing Committee for hearings and grievances.
4. FINAL_REVIEW: Final statutory determination before issuance of EoA / LoA or formal rejection.
"""

from datetime import datetime, timezone
import logging
from typing import Any
from sqlalchemy.orm import Session

from app.models.application import Application, WorkflowStage, ApplicationStatus, AIRecommendation
from app.models.document import DocumentType
from app.models.user import User, UserRole
from app.models.validation_result import ValidationResult
from app.models.verification import VerificationStatus
from app.services.audit_service import audit_service
from app.services.rule_engine import RED, AMBER
from app.services.triage_service import red_status
from app.services.verification_service import SOURCES, TEST_OVERRIDE_BANNER, verification_service

logger = logging.getLogger(__name__)

STAGE_SEQUENCE = [
    WorkflowStage.SCRUTINY,
    WorkflowStage.EVC,
    WorkflowStage.SAC_SHC,
    WorkflowStage.FINAL_REVIEW,
]


class PipelineService:
    @staticmethod
    def get_current_stage(app: Application) -> WorkflowStage:
        raw = getattr(app, "stage", None) or WorkflowStage.SCRUTINY.value
        try:
            return WorkflowStage(raw)
        except ValueError:
            return WorkflowStage.SCRUTINY

    @staticmethod
    def get_stage_ageing_days(app: Application) -> int:
        ref_time = app.submitted_at or app.updated_at or datetime.now(timezone.utc)
        if ref_time.tzinfo is None:
            ref_time = ref_time.replace(tzinfo=timezone.utc)
        now = datetime.now(timezone.utc)
        delta = now - ref_time
        return max(0, delta.days)

    def evaluate_evc_eligibility(self, db: Session, app: Application) -> dict[str, Any]:
        """Evaluate whether all supporting documents satisfy EVC automation eligibility.

        TEST_ACCEPTED is honoured ONLY for the authorised synthetic application (AICTE-2026-SYN001)
        affidavit, never treated as legally verified, and always requires human EVC inspection/review.
        """
        current_docs = [d for d in app.documents if d.is_current]
        findings = db.query(ValidationResult).filter(ValidationResult.application_id == app.id).all()
        red_state = red_status(db, app)

        blocking_reasons: list[str] = []
        test_overridden_checks: list[str] = []
        non_blocking_notices: list[str] = []
        test_override_applied = False
        affidavit_status: str | None = None

        if red_state["unreviewed"]:
            blocking_reasons.append(f"{len(red_state['unreviewed'])} unresolved RED finding(s) require officer review")
        if red_state["confirmed"]:
            blocking_reasons.append(f"{len(red_state['confirmed'])} RED anomaly(ies) were confirmed")

        for doc in current_docs:
            if doc.doc_type not in SOURCES:
                continue
            latest = verification_service.latest_by_method(doc)
            if not latest:
                blocking_reasons.append(f"{doc.original_filename} ({doc.doc_type.value}) has not completed verification")
                continue
            for v in latest:
                if doc.doc_type == DocumentType.AFFIDAVIT:
                    affidavit_status = v.status.value
                if v.status == VerificationStatus.VERIFIED:
                    continue
                if v.status == VerificationStatus.TEST_ACCEPTED:
                    if verification_service.is_authorized_test_override(app, doc):
                        test_override_applied = True
                        test_overridden_checks.append(
                            f"{doc.original_filename}: {TEST_OVERRIDE_BANNER} (TEST_ACCEPTED for EVC automation testing)"
                        )
                    else:
                        blocking_reasons.append(
                            f"{doc.original_filename}: unauthorized TEST_ACCEPTED status (restricted exclusively to AICTE-2026-SYN001 affidavit)"
                        )
                else:
                    blocking_reasons.append(
                        f"{doc.original_filename} ({doc.doc_type.value}) verification status is '{v.status.value}'"
                    )

        for f in findings:
            if f.rag != AMBER:
                continue
            if f.rule_code == "COMP-STAT-05" and test_override_applied:
                test_overridden_checks.append(f"{f.rule_code}: {f.finding} (preserved APH finding; bypassed solely for EVC test workflow)")
            elif f.check_type.value == "completeness" and f.document_id is None:
                # Unuploaded optional/physical field evidence scheduled for EVC on-site inspection
                non_blocking_notices.append(f.finding)
            else:
                blocking_reasons.append(f.finding)

        evc_checklist = [
            {
                "item_code": "EVC-INFRA-01",
                "title": "Physical Classroom Carpet Area Inspection (APH Appendix 4 Cl. 4.2)",
                "required": True,
                "status": "pending_evc_visit",
                "notes": "Verify clear internal classroom dimensions >= 66 m² across Academic Blocks.",
            },
            {
                "item_code": "EVC-LAB-02",
                "title": "Laboratory Equipment & Computing Facilities Verification (APH Appendix 5)",
                "required": True,
                "status": "pending_evc_visit",
                "notes": "Verify central stock register assets and operational lab terminals during campus inspection.",
            },
            {
                "item_code": "EVC-FAC-03",
                "title": "Faculty Payroll, Biometric Attendance & Cadre Ratio Audit (APH Appendix 7)",
                "required": True,
                "status": "pending_evc_visit",
                "notes": "Confirm regular faculty attendance and 1:2:6 cadre distribution.",
            },
            {
                "item_code": "EVC-FIRE-04",
                "title": "Fire Safety & Campus Boundary Physical Check (APH Appendix 6)",
                "required": True,
                "status": "pending_evc_visit",
                "notes": "Verify fire exits, hydrants, and physical site boundaries.",
            },
        ]
        if test_override_applied:
            evc_checklist.append({
                "item_code": "EVC-TEST-05",
                "title": "Affidavit Original e-Stamp & Notary Verification (TEST OVERRIDE – NOT LEGALLY VERIFIED)",
                "required": True,
                "status": "manual_inspection_required",
                "notes": "Test-only override active for synthetic EVC run; physical notarised e-Stamp required for any legal decision.",
            })

        eligible = len(blocking_reasons) == 0
        return {
            "eligible": eligible,
            "eligible_for_evc_automation": eligible,
            "authorisation_scope": "synthetic_test_override" if test_override_applied else "standard",
            "test_override_applied": test_override_applied,
            "test_override_banner": TEST_OVERRIDE_BANNER if test_override_applied else None,
            "affidavit_status": affidavit_status,
            "blocking_reasons": blocking_reasons,
            "test_overridden_checks": test_overridden_checks,
            "non_blocking_notices": non_blocking_notices,
            "evc_checklist": evc_checklist,
            "human_review_required": True,
        }

    def recommend_stage(self, db: Session, app: Application) -> tuple[WorkflowStage, str, list[str]]:
        """Advisory recommendation for the next pipeline stage.
        Tracenza routes and suggests; officers make the decision.
        """
        reasons: list[str] = []

        if app.status == ApplicationStatus.APPROVED:
            return WorkflowStage.FINAL_REVIEW, "Approval already recorded in ledger", ["Final decision recorded"]
        if app.status == ApplicationStatus.REJECTED:
            return WorkflowStage.SAC_SHC, "Hearing closed / Adverse determination", ["Under SAC appeal review"]

        findings = db.query(ValidationResult).filter(ValidationResult.application_id == app.id).all()
        reds = [f for f in findings if f.rag == RED]
        ambers = [f for f in findings if f.rag == AMBER]

        # Check for physical infrastructure/lab shortfalls requiring EVC on-site visit
        infra_reds = [f for f in reds if any(k in (f.rule_code or "").lower() or k in (f.check_type.value or "").lower()
                                             for k in ("lab", "bld", "geo", "land", "infra", "equipment"))]
        if infra_reds or app.ai_recommendation == AIRecommendation.INSPECTION:
            reasons.append(f"{len(infra_reds)} infrastructure/lab discrepancies flagged for physical/virtual verification")
            return WorkflowStage.EVC, "Physical/Virtual EVC inspection recommended", reasons

        # Controlled test-only EVC eligibility path for AICTE-2026-SYN001 when affidavit TEST_ACCEPTED is active
        evc_eval = self.evaluate_evc_eligibility(db, app)
        if evc_eval["test_override_applied"] and evc_eval["eligible"] and not reds:
            reasons.append(f"Eligible for EVC automation workflow ({TEST_OVERRIDE_BANNER})")
            return WorkflowStage.EVC, "EVC stage recommended (controlled synthetic test override active)", reasons

        # Check for active deficiency notices or statutory compliance hearing
        if app.status == ApplicationStatus.DEFICIENCY_FOUND or len(ambers) >= 3:
            reasons.append("Unresolved statutory clarifications / deficiency notice pending response")
            return WorkflowStage.SAC_SHC, "SAC/SHC hearing review recommended", reasons

        # If significant unresolved RED anomalies exist, stay in Scrutiny for officer triage
        if reds:
            reasons.append(f"{len(reds)} unconfirmed red compliance findings require officer resolution")
            return WorkflowStage.SCRUTINY, "Scrutiny officer review required", reasons

        # All norms clear or verified
        reasons.append("All statutory document checks and APH norms verified compliant")
        return WorkflowStage.FINAL_REVIEW, "Application eligible for Final Review", reasons

    def transition_stage(
        self,
        db: Session,
        app: Application,
        to_stage: WorkflowStage,
        officer: User,
        reason: str,
        committee_notes: str | None = None,
    ) -> Application:
        """Execute an officer-authorized stage transition.
        Enforces the principle: 'Officers decide. Tracenza routes, reminds, flags, and records.'
        """
        clean_reason = (reason or "").strip()
        if len(clean_reason) < 10:
            raise ValueError("A written reason of at least 10 characters is mandatory for stage routing")

        from_stage = self.get_current_stage(app)
        rec_stage, rec_label, _ = self.recommend_stage(db, app)
        overrides_recommendation = to_stage != rec_stage

        app.stage = to_stage.value
        app.updated_at = datetime.now(timezone.utc)
        db.commit()
        db.refresh(app)

        # Cryptographically record transition into the append-only audit ledger
        audit_service.log_event(
            db=db,
            action="STAGE_TRANSITION",
            user_id=officer.id,
            application_id=app.id,
            actor_role=officer.role.value if hasattr(officer.role, "value") else str(officer.role),
            details={
                "from_stage": from_stage.value,
                "to_stage": to_stage.value,
                "reason": clean_reason,
                "committee_notes": (committee_notes or "").strip(),
                "recommended_stage": rec_stage.value,
                "overrides_recommendation": overrides_recommendation,
                "officer_name": officer.full_name,
            },
        )
        logger.info(
            f"Application {app.application_number} transitioned from {from_stage.value} to {to_stage.value} "
            f"by {officer.email}. Reason: {clean_reason}"
        )
        return app


pipeline_service = PipelineService()

