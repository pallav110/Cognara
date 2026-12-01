"""
Governance Constants & Enums for the KB Pipeline.

Provides string enums for workflow states, gates, governance states,
approval statuses, queue statuses, and claim source kinds.
"""

from enum import Enum


class WorkflowState(str, Enum):
    CREATED = "created"
    SEGMENT_A_RUNNING = "segment_a_running"
    SEGMENT_A_EXECUTING = "segment_a_executing"
    JOIN_CLARIFICATION = "join_clarification"
    SEGMENT_B1_QUEUED = "segment_b1_queued"
    SEGMENT_B1_RUNNING = "segment_b1_running"
    SEGMENT_B1_EXECUTING = "segment_b1_executing"
    SEMANTIC_CLARIFICATION = "semantic_clarification"
    SEGMENT_B2_QUEUED = "segment_b2_queued"
    SEGMENT_B2_RUNNING = "segment_b2_running"
    SEGMENT_B2_EXECUTING = "segment_b2_executing"
    FINAL_REVIEW = "final_review"
    PUBLISH_QUEUED = "publish_queued"
    PUBLISHING = "publishing"
    COMPLETED = "completed"
    FAILED = "failed"
    EXPIRED = "expired"
    CANCEL_REQUESTED = "cancel_requested"
    CANCELLED = "cancelled"


class Gate(str, Enum):
    JOIN_CLARIFICATION = "join_clarification"
    SEMANTIC_CLARIFICATION = "semantic_clarification"


class GovernanceState(str, Enum):
    PENDING_CLARIFICATION = "pending_clarification"
    PENDING_APPROVAL = "pending_approval"
    PENDING_REVIEW_MANUAL = "pending_review_manual"
    APPROVED = "approved"
    REJECTED = "rejected"
    STALE = "stale"
    INVALID = "invalid"


class ApprovalStatus(str, Enum):
    PENDING_REVIEW = "pending_review"
    APPROVED = "approved"
    REJECTED = "rejected"
    STALE = "stale"


class QueueStatus(str, Enum):
    PENDING = "pending"
    ANSWERED = "answered"
    SKIPPED = "skipped"
    EXPIRED = "expired"


class ClaimSourceKind(str, Enum):
    SCHEMA = "schema"
    PROFILE = "profile"
    DOCUMENT = "document"
    AGENT_PROPOSAL = "agent_proposal"
    USER_ANSWER = "user_answer"


class ClaimValidationStatus(str, Enum):
    UNVALIDATED = "unvalidated"
    VALID = "valid"
    INVALID_ENDPOINT = "invalid_endpoint"
    REJECTED = "rejected"


class VectorOutboxStatus(str, Enum):
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    FAILED = "failed"


# Noise reduction & Gate 1 candidate evaluation thresholds
JOIN_CONFIDENCE_FLOOR: float = 0.50
JOIN_SCORE_MARGIN_THRESHOLD: float = 0.10
