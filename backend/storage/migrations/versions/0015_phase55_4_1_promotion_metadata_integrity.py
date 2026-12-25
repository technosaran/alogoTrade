"""Phase 5.5.4.1 PostgreSQL promotion metadata, revocation, and atomic audit integrity triggers.

Revision ID: 0015_phase55_4_1_meta_guard
Revises: 0014_phase55_4_db_hardening
Create Date: 2026-12-25 13:30:00+00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0015_phase55_4_1_meta_guard"
down_revision: str | Sequence[str] | None = "0014_phase55_4_db_hardening"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Install PostgreSQL triggers protecting promotion metadata and atomic audit linkage."""
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    op.execute(
        """
        CREATE OR REPLACE FUNCTION guard_promotion_audit_event_insert()
        RETURNS trigger AS $$
        BEGIN
            IF NEW.action IS NULL OR char_length(btrim(NEW.action)) = 0 THEN
                RAISE EXCEPTION 'Promotion audit action must be non-empty.'
                    USING ERRCODE = 'check_violation';
            END IF;
            IF NEW.actor IS NULL OR char_length(btrim(NEW.actor)) = 0 THEN
                RAISE EXCEPTION 'Promotion audit actor must be non-empty.'
                    USING ERRCODE = 'check_violation';
            END IF;
            IF NEW.reason IS NULL OR char_length(btrim(NEW.reason)) = 0 THEN
                RAISE EXCEPTION 'Promotion audit reason must be non-empty.'
                    USING ERRCODE = 'check_violation';
            END IF;

            IF NEW.action = 'VERSION_CREATED' THEN
                IF NEW.from_state IS NOT NULL OR NEW.to_state <> 'DRAFT' THEN
                    RAISE EXCEPTION 'Invalid state transition for VERSION_CREATED.'
                        USING ERRCODE = 'check_violation';
                END IF;
            ELSIF NEW.action = 'SUBMITTED_FOR_VALIDATION' THEN
                IF NEW.to_state <> 'RESEARCH_VALIDATION_PENDING' THEN
                    RAISE EXCEPTION 'Invalid state transition for SUBMITTED_FOR_VALIDATION.'
                        USING ERRCODE = 'check_violation';
                END IF;
            ELSIF NEW.action = 'ELIGIBILITY_EVALUATED' THEN
                IF NEW.from_state IS DISTINCT FROM 'RESEARCH_VALIDATION_PENDING'
                    OR NEW.to_state NOT IN ('ELIGIBLE_FOR_REVIEW', 'RESEARCH_REJECTED')
                THEN
                    RAISE EXCEPTION 'Invalid state transition for ELIGIBILITY_EVALUATED.'
                        USING ERRCODE = 'check_violation';
                END IF;
            ELSIF NEW.action = 'HUMAN_APPROVED' THEN
                IF NEW.from_state IS DISTINCT FROM 'ELIGIBLE_FOR_REVIEW'
                    OR NEW.to_state <> 'APPROVED_FOR_PAPER'
                THEN
                    RAISE EXCEPTION 'Invalid state transition for HUMAN_APPROVED.'
                        USING ERRCODE = 'check_violation';
                END IF;
            ELSIF NEW.action = 'HUMAN_REJECTED' THEN
                IF NEW.from_state NOT IN ('DRAFT', 'ELIGIBLE_FOR_REVIEW')
                    OR NEW.to_state <> 'PAPER_REJECTED'
                THEN
                    RAISE EXCEPTION 'Invalid state transition for HUMAN_REJECTED.'
                        USING ERRCODE = 'check_violation';
                END IF;
            ELSIF NEW.action = 'HUMAN_REVOKED' THEN
                IF NEW.from_state NOT IN ('APPROVED_FOR_PAPER', 'PAPER_PAUSED')
                    OR NEW.to_state <> 'PAPER_REJECTED'
                THEN
                    RAISE EXCEPTION 'Invalid state transition for HUMAN_REVOKED.'
                        USING ERRCODE = 'check_violation';
                END IF;
            ELSIF NEW.action = 'PAPER_ACTIVATED' THEN
                IF NEW.from_state IS DISTINCT FROM 'APPROVED_FOR_PAPER'
                    OR NEW.to_state <> 'PAPER_ACTIVE'
                THEN
                    RAISE EXCEPTION 'Invalid state transition for PAPER_ACTIVATED.'
                        USING ERRCODE = 'check_violation';
                END IF;
            ELSIF NEW.action = 'PAPER_PAUSED' THEN
                IF NEW.from_state IS DISTINCT FROM 'PAPER_ACTIVE'
                    OR NEW.to_state <> 'PAPER_PAUSED'
                THEN
                    RAISE EXCEPTION 'Invalid state transition for PAPER_PAUSED.'
                        USING ERRCODE = 'check_violation';
                END IF;
            ELSIF NEW.action = 'PAPER_RESUMED' THEN
                IF NEW.from_state IS DISTINCT FROM 'PAPER_PAUSED'
                    OR NEW.to_state <> 'PAPER_ACTIVE'
                THEN
                    RAISE EXCEPTION 'Invalid state transition for PAPER_RESUMED.'
                        USING ERRCODE = 'check_violation';
                END IF;
            ELSIF NEW.action = 'SNAPSHOT_REVISED' THEN
                IF NEW.from_state NOT IN ('APPROVED_FOR_PAPER', 'PAPER_PAUSED')
                    OR NEW.to_state <> 'APPROVED_FOR_PAPER'
                THEN
                    RAISE EXCEPTION 'Invalid state transition for SNAPSHOT_REVISED.'
                        USING ERRCODE = 'check_violation';
                END IF;
            ELSIF NEW.action = 'ARCHIVED' THEN
                IF NEW.to_state <> 'PAPER_ARCHIVED' THEN
                    RAISE EXCEPTION 'Invalid state transition for ARCHIVED.'
                        USING ERRCODE = 'check_violation';
                END IF;
            ELSE
                RAISE EXCEPTION 'Unsupported promotion audit action: %.', NEW.action
                    USING ERRCODE = 'check_violation';
            END IF;

            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION track_promotion_audit_event_tx()
        RETURNS trigger AS $$
        DECLARE
            cur_list jsonb;
            entry jsonb;
        BEGIN
            cur_list := COALESCE(
                NULLIF(current_setting('alogotrade.tx_pae_events', true), ''),
                '[]'
            )::jsonb;
            entry := jsonb_build_object(
                'promotion_id', NEW.promotion_id::text,
                'strategy_version_id', NEW.strategy_version_id::text,
                'from_state', NEW.from_state,
                'to_state', NEW.to_state,
                'action', NEW.action,
                'actor', NEW.actor
            );
            PERFORM set_config(
                'alogotrade.tx_pae_events',
                (cur_list || jsonb_build_array(entry))::text,
                true
            );
            RETURN NULL;
        END;
        $$ LANGUAGE plpgsql;
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION track_system_audit_event_tx()
        RETURNS trigger AS $$
        DECLARE
            cur_list jsonb;
            entry jsonb;
        BEGIN
            IF NEW.entity_type IN ('strategy_promotion', 'strategy_version') THEN
                cur_list := COALESCE(
                    NULLIF(current_setting('alogotrade.tx_ae_events', true), ''),
                    '[]'
                )::jsonb;
                entry := jsonb_build_object(
                    'entity_type', NEW.entity_type,
                    'entity_id', NEW.entity_id,
                    'event_type', NEW.event_type,
                    'actor', NEW.actor,
                    'payload_promo_id', NEW.payload->>'promotion_id',
                    'from_state', NEW.payload->>'from_state',
                    'to_state', NEW.payload->>'to_state'
                );
                PERFORM set_config(
                    'alogotrade.tx_ae_events',
                    (cur_list || jsonb_build_array(entry))::text,
                    true
                );
            END IF;
            RETURN NULL;
        END;
        $$ LANGUAGE plpgsql;
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION guard_strategy_promotion_insert()
        RETURNS trigger AS $$
        BEGIN
            IF NEW.current_state <> 'DRAFT'
                OR NEW.eligibility_status <> 'NOT_EVALUATED'
                OR NEW.reviewer_id IS NOT NULL
                OR NEW.reviewer_role IS NOT NULL
                OR NEW.approval_timestamp IS NOT NULL
                OR NEW.approval_decision IS NOT NULL
                OR NEW.approval_notes IS NOT NULL
                OR NEW.rejection_reason IS NOT NULL
                OR NEW.validation_evidence_json IS NOT NULL
                OR NEW.approved_risk_config_json IS NOT NULL
            THEN
                RAISE EXCEPTION
                    'New strategy_promotions rows must start in DRAFT with null approval fields.'
                    USING ERRCODE = 'check_violation';
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION guard_strategy_promotion_state_transition()
        RETURNS trigger AS $$
        DECLARE
            v_created_by text;
            v_val_id uuid;
            v_val_ok boolean;
        BEGIN
            IF OLD.id IS DISTINCT FROM NEW.id
                OR OLD.strategy_version_id IS DISTINCT FROM NEW.strategy_version_id
                OR OLD.created_at IS DISTINCT FROM NEW.created_at
                OR (
                    OLD.idempotency_key IS NOT NULL
                    AND OLD.idempotency_key IS DISTINCT FROM NEW.idempotency_key
                )
            THEN
                RAISE EXCEPTION 'strategy_promotions immutable identity fields cannot change.'
                    USING ERRCODE = 'check_violation';
            END IF;

            IF OLD.approval_decision = 'REVOKED' THEN
                IF (
                    NEW.current_state IS DISTINCT FROM OLD.current_state
                    AND NOT (
                        OLD.current_state = 'PAPER_REJECTED'
                        AND NEW.current_state = 'PAPER_ARCHIVED'
                    )
                )
                    OR OLD.eligibility_status IS DISTINCT FROM NEW.eligibility_status
                    OR OLD.eligibility_policy_json IS DISTINCT FROM NEW.eligibility_policy_json
                    OR OLD.eligibility_report_json IS DISTINCT FROM NEW.eligibility_report_json
                    OR OLD.reviewer_id IS DISTINCT FROM NEW.reviewer_id
                    OR OLD.reviewer_role IS DISTINCT FROM NEW.reviewer_role
                    OR OLD.approval_timestamp IS DISTINCT FROM NEW.approval_timestamp
                    OR OLD.approval_decision IS DISTINCT FROM NEW.approval_decision
                    OR OLD.approval_notes IS DISTINCT FROM NEW.approval_notes
                    OR OLD.rejection_reason IS DISTINCT FROM NEW.rejection_reason
                    OR OLD.validation_evidence_json IS DISTINCT FROM NEW.validation_evidence_json
                    OR OLD.approved_risk_config_json IS DISTINCT FROM NEW.approved_risk_config_json
                THEN
                    RAISE EXCEPTION
                        'Revoked approval record and history cannot be altered.'
                        USING ERRCODE = 'check_violation';
                END IF;
                RETURN NEW;
            END IF;

            IF NEW.current_state IS NOT DISTINCT FROM OLD.current_state THEN
                IF OLD.eligibility_status IS DISTINCT FROM NEW.eligibility_status
                    OR OLD.eligibility_policy_json IS DISTINCT FROM NEW.eligibility_policy_json
                    OR OLD.eligibility_report_json IS DISTINCT FROM NEW.eligibility_report_json
                    OR OLD.reviewer_id IS DISTINCT FROM NEW.reviewer_id
                    OR OLD.reviewer_role IS DISTINCT FROM NEW.reviewer_role
                    OR OLD.approval_timestamp IS DISTINCT FROM NEW.approval_timestamp
                    OR OLD.approval_decision IS DISTINCT FROM NEW.approval_decision
                    OR OLD.approval_notes IS DISTINCT FROM NEW.approval_notes
                    OR OLD.rejection_reason IS DISTINCT FROM NEW.rejection_reason
                    OR OLD.validation_evidence_json IS DISTINCT FROM NEW.validation_evidence_json
                    OR OLD.approved_risk_config_json IS DISTINCT FROM NEW.approved_risk_config_json
                    OR OLD.idempotency_key IS DISTINCT FROM NEW.idempotency_key
                THEN
                    RAISE EXCEPTION
                        'Approval/eligibility metadata cannot be modified without valid transition.'
                        USING ERRCODE = 'check_violation';
                END IF;
                RETURN NEW;
            END IF;

            IF NOT (
                (OLD.current_state = 'DRAFT' AND NEW.current_state IN (
                    'RESEARCH_VALIDATION_PENDING', 'PAPER_REJECTED', 'PAPER_ARCHIVED'
                ))
                OR (OLD.current_state = 'RESEARCH_VALIDATION_PENDING' AND NEW.current_state IN (
                    'ELIGIBLE_FOR_REVIEW', 'RESEARCH_REJECTED'
                ))
                OR (OLD.current_state = 'RESEARCH_REJECTED' AND NEW.current_state IN (
                    'RESEARCH_VALIDATION_PENDING', 'PAPER_ARCHIVED'
                ))
                OR (OLD.current_state = 'ELIGIBLE_FOR_REVIEW' AND NEW.current_state IN (
                    'APPROVED_FOR_PAPER', 'PAPER_REJECTED', 'RESEARCH_VALIDATION_PENDING'
                ))
                OR (OLD.current_state = 'APPROVED_FOR_PAPER' AND NEW.current_state IN (
                    'PAPER_ACTIVE', 'PAPER_PAUSED', 'PAPER_REJECTED', 'PAPER_ARCHIVED'
                ))
                OR (OLD.current_state = 'PAPER_ACTIVE' AND NEW.current_state IN (
                    'PAPER_PAUSED', 'PAPER_ARCHIVED'
                ))
                OR (OLD.current_state = 'PAPER_PAUSED' AND NEW.current_state IN (
                    'PAPER_ACTIVE', 'APPROVED_FOR_PAPER', 'PAPER_REJECTED', 'PAPER_ARCHIVED'
                ))
                OR (OLD.current_state = 'PAPER_REJECTED' AND NEW.current_state IN (
                    'PAPER_ARCHIVED'
                ))
                OR (OLD.current_state = 'PAPER_ARCHIVED' AND NEW.current_state IN (
                    'RESEARCH_VALIDATION_PENDING'
                ))
            ) THEN
                RAISE EXCEPTION 'Forbidden promotion state transition: % -> %.',
                    OLD.current_state, NEW.current_state
                    USING ERRCODE = 'check_violation';
            END IF;

            IF NEW.current_state = 'RESEARCH_VALIDATION_PENDING' THEN
                IF OLD.eligibility_status IS DISTINCT FROM NEW.eligibility_status
                    OR OLD.eligibility_policy_json IS DISTINCT FROM NEW.eligibility_policy_json
                    OR OLD.eligibility_report_json IS DISTINCT FROM NEW.eligibility_report_json
                    OR OLD.reviewer_id IS DISTINCT FROM NEW.reviewer_id
                    OR OLD.reviewer_role IS DISTINCT FROM NEW.reviewer_role
                    OR OLD.approval_timestamp IS DISTINCT FROM NEW.approval_timestamp
                    OR OLD.approval_decision IS DISTINCT FROM NEW.approval_decision
                    OR OLD.approval_notes IS DISTINCT FROM NEW.approval_notes
                    OR OLD.rejection_reason IS DISTINCT FROM NEW.rejection_reason
                    OR OLD.validation_evidence_json IS DISTINCT FROM NEW.validation_evidence_json
                    OR OLD.approved_risk_config_json IS DISTINCT FROM NEW.approved_risk_config_json
                THEN
                    RAISE EXCEPTION 'Cannot mutate promotion metadata on validation submission.'
                        USING ERRCODE = 'check_violation';
                END IF;
                RETURN NEW;
            END IF;

            IF OLD.current_state = 'RESEARCH_VALIDATION_PENDING'
                AND NEW.current_state IN ('ELIGIBLE_FOR_REVIEW', 'RESEARCH_REJECTED')
            THEN
                IF NEW.current_state = 'ELIGIBLE_FOR_REVIEW'
                    AND NEW.eligibility_status NOT IN ('ELIGIBLE', 'REVIEW_REQUIRED')
                THEN
                    RAISE EXCEPTION 'ELIGIBLE_FOR_REVIEW requires ELIGIBLE or REVIEW_REQUIRED.'
                        USING ERRCODE = 'check_violation';
                END IF;
                IF NEW.current_state = 'RESEARCH_REJECTED'
                    AND NEW.eligibility_status <> 'BLOCKED'
                THEN
                    RAISE EXCEPTION 'RESEARCH_REJECTED requires eligibility_status=BLOCKED.'
                        USING ERRCODE = 'check_violation';
                END IF;
                IF NEW.eligibility_policy_json IS NULL
                    OR NEW.eligibility_report_json IS NULL
                    OR NEW.validation_evidence_json IS NULL
                    OR NEW.reviewer_id IS NOT NULL
                    OR NEW.reviewer_role IS NOT NULL
                    OR NEW.approval_timestamp IS NOT NULL
                    OR NEW.approval_decision IS NOT NULL
                    OR NEW.approval_notes IS NOT NULL
                    OR NEW.rejection_reason IS NOT NULL
                    OR NEW.approved_risk_config_json IS NOT NULL
                THEN
                    RAISE EXCEPTION 'Eligibility evaluation cannot set or retain approval metadata.'
                        USING ERRCODE = 'check_violation';
                END IF;
                RETURN NEW;
            END IF;

            IF OLD.current_state = 'ELIGIBLE_FOR_REVIEW'
                AND NEW.current_state = 'APPROVED_FOR_PAPER'
            THEN
                IF OLD.eligibility_status NOT IN ('ELIGIBLE', 'REVIEW_REQUIRED')
                    OR OLD.eligibility_status IS DISTINCT FROM NEW.eligibility_status
                    OR OLD.eligibility_policy_json IS DISTINCT FROM NEW.eligibility_policy_json
                    OR OLD.eligibility_report_json IS DISTINCT FROM NEW.eligibility_report_json
                THEN
                    RAISE EXCEPTION 'Approval requires valid unchanged eligibility state.'
                        USING ERRCODE = 'check_violation';
                END IF;
                IF NEW.approval_decision IS DISTINCT FROM 'APPROVED'
                    OR NEW.reviewer_id IS NULL
                    OR char_length(btrim(NEW.reviewer_id)) < 2
                    OR lower(btrim(NEW.reviewer_id)) IN (
                        'auto', 'automation', 'bot', 'system', 'scheduler', 'cron', 'anonymous'
                    )
                    OR NEW.reviewer_role NOT IN ('PORTFOLIO_MANAGER', 'RISK_REVIEWER')
                    OR NEW.approval_timestamp IS NULL
                    OR NEW.approval_notes IS NULL
                    OR char_length(btrim(NEW.approval_notes)) = 0
                    OR NEW.rejection_reason IS NOT NULL
                THEN
                    RAISE EXCEPTION
                        'Approval requires reviewer, role, decision, timestamp, notes.'
                        USING ERRCODE = 'check_violation';
                END IF;

                SELECT created_by INTO v_created_by
                FROM strategy_versions
                WHERE id = NEW.strategy_version_id;

                IF NOT FOUND OR lower(btrim(v_created_by)) = lower(btrim(NEW.reviewer_id)) THEN
                    RAISE EXCEPTION 'Self-approval forbidden at database level.'
                        USING ERRCODE = 'check_violation';
                END IF;

                IF NEW.validation_evidence_json IS NULL
                    OR NOT (NEW.validation_evidence_json ? 'validation_run_id')
                THEN
                    RAISE EXCEPTION 'Approval requires persisted independent validation_run_id.'
                        USING ERRCODE = 'check_violation';
                END IF;
                BEGIN
                    v_val_id := (NEW.validation_evidence_json->>'validation_run_id')::uuid;
                EXCEPTION WHEN invalid_text_representation THEN
                    RAISE EXCEPTION 'Invalid validation_run_id UUID in validation_evidence_json.'
                        USING ERRCODE = 'check_violation';
                END;

                SELECT TRUE INTO v_val_ok
                FROM validation_runs
                WHERE id = v_val_id
                    AND strategy_version_id = NEW.strategy_version_id
                    AND validation_status = 'PASSED'
                    AND failed_check_count = 0
                    AND validated_by = 'system:independent_verifier';

                IF NOT FOUND THEN
                    RAISE EXCEPTION
                        'Referenced independent validation run is missing or failed.'
                        USING ERRCODE = 'check_violation';
                END IF;

                IF NEW.approved_risk_config_json IS NULL
                    OR jsonb_typeof(NEW.approved_risk_config_json) <> 'object'
                    OR COALESCE(
                        NEW.approved_risk_config_json->'allow_short_selling',
                        'false'::jsonb
                    ) NOT IN ('false'::jsonb, '"false"'::jsonb, '"False"'::jsonb)
                    OR NEW.approved_risk_config_json->>'leverage' NOT IN ('1', '1.0')
                THEN
                    RAISE EXCEPTION
                        'Approval requires valid 1x long-only approved_risk_config_json.'
                        USING ERRCODE = 'check_violation';
                END IF;
                RETURN NEW;
            END IF;

            IF OLD.current_state IN ('DRAFT', 'ELIGIBLE_FOR_REVIEW')
                AND NEW.current_state = 'PAPER_REJECTED'
            THEN
                IF NEW.approval_decision IS DISTINCT FROM 'REJECTED'
                    OR NEW.reviewer_id IS NULL
                    OR char_length(btrim(NEW.reviewer_id)) < 2
                    OR lower(btrim(NEW.reviewer_id)) IN (
                        'auto', 'automation', 'bot', 'system', 'scheduler', 'cron', 'anonymous'
                    )
                    OR NEW.reviewer_role NOT IN (
                        'PORTFOLIO_MANAGER', 'RISK_REVIEWER', 'RESEARCH_OWNER'
                    )
                    OR NEW.approval_timestamp IS NULL
                    OR NEW.rejection_reason IS NULL
                    OR char_length(btrim(NEW.rejection_reason)) = 0
                    OR NEW.approved_risk_config_json IS NOT NULL
                    OR OLD.eligibility_status IS DISTINCT FROM NEW.eligibility_status
                    OR OLD.eligibility_policy_json IS DISTINCT FROM NEW.eligibility_policy_json
                    OR OLD.eligibility_report_json IS DISTINCT FROM NEW.eligibility_report_json
                    OR OLD.validation_evidence_json IS DISTINCT FROM NEW.validation_evidence_json
                THEN
                    RAISE EXCEPTION
                        'Rejection requires REJECTED decision, reviewer metadata, and reason.'
                        USING ERRCODE = 'check_violation';
                END IF;
                RETURN NEW;
            END IF;

            IF OLD.current_state IN ('APPROVED_FOR_PAPER', 'PAPER_PAUSED')
                AND NEW.current_state = 'PAPER_REJECTED'
            THEN
                IF OLD.approval_decision IS DISTINCT FROM 'APPROVED'
                    OR NEW.approval_decision IS DISTINCT FROM 'REVOKED'
                    OR NEW.reviewer_id IS NULL
                    OR char_length(btrim(NEW.reviewer_id)) < 2
                    OR lower(btrim(NEW.reviewer_id)) IN (
                        'auto', 'automation', 'bot', 'system', 'scheduler', 'cron', 'anonymous'
                    )
                    OR NEW.reviewer_role NOT IN ('PORTFOLIO_MANAGER', 'RISK_REVIEWER')
                    OR NEW.rejection_reason IS NULL
                    OR char_length(btrim(NEW.rejection_reason)) < 3
                    OR OLD.approval_timestamp IS DISTINCT FROM NEW.approval_timestamp
                    OR OLD.approval_notes IS DISTINCT FROM NEW.approval_notes
                    OR OLD.validation_evidence_json IS DISTINCT FROM NEW.validation_evidence_json
                    OR OLD.approved_risk_config_json IS DISTINCT FROM NEW.approved_risk_config_json
                    OR OLD.eligibility_status IS DISTINCT FROM NEW.eligibility_status
                    OR OLD.eligibility_policy_json IS DISTINCT FROM NEW.eligibility_policy_json
                    OR OLD.eligibility_report_json IS DISTINCT FROM NEW.eligibility_report_json
                THEN
                    RAISE EXCEPTION
                        'Revocation requires REVOKED decision and intact approval history.'
                        USING ERRCODE = 'check_violation';
                END IF;
                RETURN NEW;
            END IF;

            IF NEW.current_state <> 'PAPER_ARCHIVED'
                AND OLD.approval_decision IS DISTINCT FROM 'APPROVED'
            THEN
                RAISE EXCEPTION 'Operational paper transition requires prior APPROVED decision.'
                    USING ERRCODE = 'check_violation';
            END IF;

            IF OLD.eligibility_status IS DISTINCT FROM NEW.eligibility_status
                OR OLD.eligibility_policy_json IS DISTINCT FROM NEW.eligibility_policy_json
                OR OLD.eligibility_report_json IS DISTINCT FROM NEW.eligibility_report_json
                OR OLD.reviewer_id IS DISTINCT FROM NEW.reviewer_id
                OR OLD.reviewer_role IS DISTINCT FROM NEW.reviewer_role
                OR OLD.approval_timestamp IS DISTINCT FROM NEW.approval_timestamp
                OR OLD.approval_decision IS DISTINCT FROM NEW.approval_decision
                OR OLD.approval_notes IS DISTINCT FROM NEW.approval_notes
                OR OLD.rejection_reason IS DISTINCT FROM NEW.rejection_reason
                OR OLD.validation_evidence_json IS DISTINCT FROM NEW.validation_evidence_json
                OR OLD.approved_risk_config_json IS DISTINCT FROM NEW.approved_risk_config_json
            THEN
                RAISE EXCEPTION 'Operational/archive transitions cannot mutate approval metadata.'
                    USING ERRCODE = 'check_violation';
            END IF;

            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION verify_strategy_promotion_commit_coherence()
        RETURNS trigger AS $$
        DECLARE
            pae_events jsonb;
            ae_events jsonb;
            expected_action text;
            require_reviewer_actor boolean := false;
            has_pae boolean := false;
            has_ae boolean := false;
            has_snap boolean := false;
            sv_locked boolean := false;
            final_promo_state text;
            live_snap_count integer := 0;
        BEGIN
            pae_events := COALESCE(
                NULLIF(current_setting('alogotrade.tx_pae_events', true), ''),
                '[]'
            )::jsonb;
            ae_events := COALESCE(
                NULLIF(current_setting('alogotrade.tx_ae_events', true), ''),
                '[]'
            )::jsonb;

            IF TG_OP = 'INSERT' THEN
                SELECT EXISTS (
                    SELECT 1
                    FROM jsonb_array_elements(pae_events) elem
                    WHERE elem->>'promotion_id' = NEW.id::text
                        AND elem->'from_state' = 'null'::jsonb
                        AND elem->>'to_state' = 'DRAFT'
                        AND elem->>'action' = 'VERSION_CREATED'
                ) INTO has_pae;

                SELECT EXISTS (
                    SELECT 1
                    FROM jsonb_array_elements(ae_events) elem
                    WHERE elem->>'entity_type' = 'strategy_version'
                        AND elem->>'event_type' = 'STRATEGY_VERSION_CREATED'
                        AND elem->>'payload_promo_id' = NEW.id::text
                ) INTO has_ae;

                IF NOT has_pae OR NOT has_ae THEN
                    RAISE EXCEPTION 'Promotion creation requires immutable audit events in same tx.'
                        USING ERRCODE = 'check_violation';
                END IF;
                RETURN NULL;
            END IF;

            IF NEW.current_state IS NOT DISTINCT FROM OLD.current_state THEN
                RETURN NULL;
            END IF;

            IF NEW.current_state = 'RESEARCH_VALIDATION_PENDING' THEN
                expected_action := 'SUBMITTED_FOR_VALIDATION';
            ELSIF OLD.current_state = 'RESEARCH_VALIDATION_PENDING'
                AND NEW.current_state IN ('ELIGIBLE_FOR_REVIEW', 'RESEARCH_REJECTED')
            THEN
                expected_action := 'ELIGIBILITY_EVALUATED';
            ELSIF OLD.current_state = 'ELIGIBLE_FOR_REVIEW'
                AND NEW.current_state = 'APPROVED_FOR_PAPER'
            THEN
                expected_action := 'HUMAN_APPROVED';
                require_reviewer_actor := true;
            ELSIF OLD.current_state IN ('DRAFT', 'ELIGIBLE_FOR_REVIEW')
                AND NEW.current_state = 'PAPER_REJECTED'
            THEN
                expected_action := 'HUMAN_REJECTED';
                require_reviewer_actor := true;
            ELSIF OLD.current_state IN ('APPROVED_FOR_PAPER', 'PAPER_PAUSED')
                AND NEW.current_state = 'PAPER_REJECTED'
            THEN
                expected_action := 'HUMAN_REVOKED';
                require_reviewer_actor := true;
            ELSIF OLD.current_state = 'APPROVED_FOR_PAPER'
                AND NEW.current_state = 'PAPER_ACTIVE'
            THEN
                expected_action := 'PAPER_ACTIVATED';
            ELSIF OLD.current_state = 'PAPER_ACTIVE'
                AND NEW.current_state = 'PAPER_PAUSED'
            THEN
                expected_action := 'PAPER_PAUSED';
            ELSIF OLD.current_state = 'PAPER_PAUSED'
                AND NEW.current_state = 'PAPER_ACTIVE'
            THEN
                expected_action := 'PAPER_RESUMED';
            ELSIF OLD.current_state = 'PAPER_PAUSED'
                AND NEW.current_state = 'APPROVED_FOR_PAPER'
            THEN
                expected_action := 'SNAPSHOT_REVISED';
            ELSIF NEW.current_state = 'PAPER_ARCHIVED' THEN
                expected_action := 'ARCHIVED';
            ELSE
                RAISE EXCEPTION 'Unmapped promotion transition: % -> %.',
                    OLD.current_state, NEW.current_state
                    USING ERRCODE = 'check_violation';
            END IF;

            SELECT EXISTS (
                SELECT 1
                FROM jsonb_array_elements(pae_events) elem
                WHERE elem->>'promotion_id' = NEW.id::text
                    AND elem->>'from_state' = OLD.current_state
                    AND elem->>'to_state' = NEW.current_state
                    AND elem->>'action' = expected_action
                    AND (NOT require_reviewer_actor OR elem->>'actor' = NEW.reviewer_id)
            ) INTO has_pae;

            SELECT EXISTS (
                SELECT 1
                FROM jsonb_array_elements(ae_events) elem
                WHERE elem->>'entity_type' = 'strategy_promotion'
                    AND elem->>'entity_id' = NEW.id::text
                    AND elem->>'event_type' = ('PROMOTION_' || expected_action)
                    AND elem->>'from_state' = OLD.current_state
                    AND elem->>'to_state' = NEW.current_state
                    AND (NOT require_reviewer_actor OR elem->>'actor' = NEW.reviewer_id)
            ) INTO has_ae;

            IF NOT has_pae OR NOT has_ae THEN
                RAISE EXCEPTION
                    'Transition (% -> %) blocked without matching governance and audit events.',
                    OLD.current_state, NEW.current_state
                    USING ERRCODE = 'check_violation';
            END IF;

            IF OLD.current_state = 'ELIGIBLE_FOR_REVIEW'
                AND NEW.current_state = 'APPROVED_FOR_PAPER'
            THEN
                SELECT current_state INTO final_promo_state
                FROM strategy_promotions
                WHERE id = NEW.id;

                SELECT EXISTS (
                    SELECT 1
                    FROM paper_deployment_snapshots
                    WHERE promotion_id = NEW.id
                        AND strategy_version_id = NEW.strategy_version_id
                        AND approved_by = NEW.reviewer_id
                        AND starting_paper_capital > 0
                        AND char_length(snapshot_checksum_sha256) = 64
                        AND (
                            deployment_status IN ('APPROVED_READY', 'ACTIVE', 'PAUSED')
                            OR (
                                final_promo_state IN ('PAPER_REJECTED', 'PAPER_ARCHIVED')
                                AND deployment_status = 'ARCHIVED'
                            )
                        )
                ) INTO has_snap;

                SELECT is_locked INTO sv_locked
                FROM strategy_versions
                WHERE id = NEW.strategy_version_id;

                IF NOT has_snap OR COALESCE(sv_locked, false) = false THEN
                    RAISE EXCEPTION
                        'Approval requires locked strategy_version and valid deployment snapshot.'
                        USING ERRCODE = 'check_violation';
                END IF;
            END IF;

            IF expected_action = 'HUMAN_REVOKED' THEN
                SELECT count(*) INTO live_snap_count
                FROM paper_deployment_snapshots
                WHERE promotion_id = NEW.id
                    AND deployment_status IN ('APPROVED_READY', 'ACTIVE', 'PAUSED');

                IF live_snap_count > 0 THEN
                    RAISE EXCEPTION
                        'Revoked promotion cannot leave non-archived deployment snapshots.'
                        USING ERRCODE = 'check_violation';
                END IF;
            END IF;

            RETURN NULL;
        END;
        $$ LANGUAGE plpgsql;
        """
    )

    op.execute(
        """
        CREATE TRIGGER trg_promotion_audit_events_validate_insert
        BEFORE INSERT ON promotion_audit_events
        FOR EACH ROW EXECUTE FUNCTION guard_promotion_audit_event_insert();
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_promotion_audit_events_track_tx
        AFTER INSERT ON promotion_audit_events
        FOR EACH ROW EXECUTE FUNCTION track_promotion_audit_event_tx();
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_audit_events_track_tx
        AFTER INSERT ON audit_events
        FOR EACH ROW EXECUTE FUNCTION track_system_audit_event_tx();
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_strategy_promotions_guard_insert
        BEFORE INSERT ON strategy_promotions
        FOR EACH ROW EXECUTE FUNCTION guard_strategy_promotion_insert();
        """
    )
    op.execute(
        """
        CREATE CONSTRAINT TRIGGER trg_strategy_promotions_commit_coherence
        AFTER INSERT OR UPDATE ON strategy_promotions
        DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION verify_strategy_promotion_commit_coherence();
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION grant_quant_runtime_privileges(target_role text)
        RETURNS void AS $$
        DECLARE
            is_super boolean;
            tbl text;
        BEGIN
            SELECT rolsuper INTO is_super FROM pg_roles WHERE rolname = target_role;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Target role (%) does not exist.', target_role
                    USING ERRCODE = 'undefined_object';
            END IF;
            IF is_super THEN
                RAISE EXCEPTION 'Runtime role (%) must not be a PostgreSQL superuser.', target_role
                    USING ERRCODE = 'check_violation';
            END IF;

            EXECUTE format('GRANT USAGE ON SCHEMA public TO %I', target_role);
            EXECUTE format(
                'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO %I',
                target_role
            );
            EXECUTE format(
                'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO %I',
                target_role
            );
            EXECUTE format('REVOKE CREATE ON SCHEMA public FROM %I', target_role);
            EXECUTE format(
                'REVOKE TRUNCATE, TRIGGER, REFERENCES ON ALL TABLES IN SCHEMA public FROM %I',
                target_role
            );

            FOREACH tbl IN ARRAY ARRAY[
                'journal_entries',
                'ledger_postings',
                'paper_session_events',
                'execution_reconciliation_runs',
                'audit_events',
                'order_state_transitions',
                'corporate_actions',
                'promotion_audit_events'
            ] LOOP
                IF to_regclass('public.' || tbl) IS NOT NULL THEN
                    EXECUTE format(
                        'REVOKE UPDATE, DELETE, TRUNCATE, TRIGGER ON TABLE %I FROM %I',
                        tbl,
                        target_role
                    );
                    EXECUTE format('GRANT SELECT, INSERT ON TABLE %I TO %I', tbl, target_role);
                END IF;
            END LOOP;

            FOREACH tbl IN ARRAY ARRAY[
                'strategy_versions',
                'validation_runs',
                'strategy_promotions',
                'paper_deployment_snapshots'
            ] LOOP
                IF to_regclass('public.' || tbl) IS NOT NULL THEN
                    EXECUTE format(
                        'REVOKE DELETE, TRUNCATE, TRIGGER ON TABLE %I FROM %I',
                        tbl,
                        target_role
                    );
                END IF;
            END LOOP;

            IF to_regclass('public.strategy_versions') IS NOT NULL THEN
                EXECUTE format(
                    'REVOKE UPDATE ON TABLE strategy_versions FROM %I',
                    target_role
                );
                EXECUTE format(
                    'GRANT UPDATE (is_locked, lifecycle_status) ON TABLE strategy_versions TO %I',
                    target_role
                );
            END IF;
        END;
        $$ LANGUAGE plpgsql;
        """
    )
    op.execute("REVOKE ALL ON FUNCTION grant_quant_runtime_privileges(text) FROM PUBLIC;")
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'quant_app_role') THEN
                PERFORM grant_quant_runtime_privileges('quant_app_role');
            END IF;
        END
        $$;
        """
    )


def downgrade() -> None:
    """Restore Phase 5.5.4 state-machine trigger and drop 5.5.4.1 triggers/functions."""
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    op.execute("DROP FUNCTION IF EXISTS grant_quant_runtime_privileges(text);")

    op.execute(
        "DROP TRIGGER IF EXISTS trg_strategy_promotions_commit_coherence ON strategy_promotions;"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS trg_strategy_promotions_guard_insert ON strategy_promotions;"
    )
    op.execute("DROP TRIGGER IF EXISTS trg_audit_events_track_tx ON audit_events;")
    op.execute(
        "DROP TRIGGER IF EXISTS trg_promotion_audit_events_track_tx ON promotion_audit_events;"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS trg_promotion_audit_events_validate_insert "
        "ON promotion_audit_events;"
    )

    op.execute("DROP FUNCTION IF EXISTS verify_strategy_promotion_commit_coherence();")
    op.execute("DROP FUNCTION IF EXISTS guard_strategy_promotion_insert();")
    op.execute("DROP FUNCTION IF EXISTS track_system_audit_event_tx();")
    op.execute("DROP FUNCTION IF EXISTS track_promotion_audit_event_tx();")
    op.execute("DROP FUNCTION IF EXISTS guard_promotion_audit_event_insert();")

    op.execute(
        """
        CREATE OR REPLACE FUNCTION guard_strategy_promotion_state_transition()
        RETURNS trigger AS $$
        BEGIN
            IF NEW.current_state IS DISTINCT FROM OLD.current_state THEN
                IF NOT (
                    (OLD.current_state = 'DRAFT' AND NEW.current_state IN (
                        'RESEARCH_VALIDATION_PENDING', 'PAPER_REJECTED', 'PAPER_ARCHIVED'
                    ))
                    OR (OLD.current_state = 'RESEARCH_VALIDATION_PENDING'
                        AND NEW.current_state IN (
                            'ELIGIBLE_FOR_REVIEW', 'RESEARCH_REJECTED'
                        ))
                    OR (OLD.current_state = 'RESEARCH_REJECTED' AND NEW.current_state IN (
                        'RESEARCH_VALIDATION_PENDING', 'PAPER_ARCHIVED'
                    ))
                    OR (OLD.current_state = 'ELIGIBLE_FOR_REVIEW' AND NEW.current_state IN (
                        'APPROVED_FOR_PAPER', 'PAPER_REJECTED', 'RESEARCH_VALIDATION_PENDING'
                    ))
                    OR (OLD.current_state = 'APPROVED_FOR_PAPER' AND NEW.current_state IN (
                        'PAPER_ACTIVE', 'PAPER_PAUSED', 'PAPER_REJECTED', 'PAPER_ARCHIVED'
                    ))
                    OR (OLD.current_state = 'PAPER_ACTIVE' AND NEW.current_state IN (
                        'PAPER_PAUSED', 'PAPER_ARCHIVED'
                    ))
                    OR (OLD.current_state = 'PAPER_PAUSED' AND NEW.current_state IN (
                        'PAPER_ACTIVE', 'APPROVED_FOR_PAPER', 'PAPER_REJECTED',
                        'PAPER_ARCHIVED'
                    ))
                    OR (OLD.current_state = 'PAPER_REJECTED' AND NEW.current_state IN (
                        'PAPER_ARCHIVED'
                    ))
                    OR (OLD.current_state = 'PAPER_ARCHIVED' AND NEW.current_state IN (
                        'RESEARCH_VALIDATION_PENDING'
                    ))
                ) THEN
                    RAISE EXCEPTION 'Forbidden promotion state transition: % -> %.',
                        OLD.current_state, NEW.current_state
                        USING ERRCODE = 'check_violation';
                END IF;
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
        """
    )
