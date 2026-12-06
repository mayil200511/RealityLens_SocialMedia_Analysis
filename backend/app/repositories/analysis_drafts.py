"""Owner-scoped persistence operations for analysis drafts."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.db.models.analysis_draft import AnalysisDraft


class AnalysisDraftRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    def create(
        self,
        *,
        user_id: UUID,
        original_query: str,
        confirmed_interpretation_snapshot: dict,
        configuration_snapshot: dict,
        interpretation_version: str,
        created_at: datetime,
        expires_at: datetime,
    ) -> AnalysisDraft:
        draft = AnalysisDraft(
            user_id=user_id,
            original_query=original_query,
            confirmed_interpretation_snapshot=confirmed_interpretation_snapshot,
            configuration_snapshot=configuration_snapshot,
            interpretation_version=interpretation_version,
            draft_revision=1,
            created_at=created_at,
            expires_at=expires_at,
            consumed_at=None,
        )
        try:
            self.db.add(draft)
            self.db.commit()
            self.db.refresh(draft)
        except Exception:
            self.db.rollback()
            raise
        return draft

    def get_for_user(self, draft_id: UUID, user_id: UUID) -> AnalysisDraft | None:
        return self.db.scalar(
            select(AnalysisDraft).where(
                AnalysisDraft.id == draft_id,
                AnalysisDraft.user_id == user_id,
            )
        )

    def update_for_revision(
        self,
        *,
        draft_id: UUID,
        user_id: UUID,
        expected_revision: int,
        now: datetime,
        configuration_snapshot: dict,
    ) -> bool:
        """Atomically update only a live, unconsumed draft at the expected revision."""
        try:
            result = self.db.execute(
                update(AnalysisDraft)
                .where(
                    AnalysisDraft.id == draft_id,
                    AnalysisDraft.user_id == user_id,
                    AnalysisDraft.draft_revision == expected_revision,
                    AnalysisDraft.expires_at > now,
                    AnalysisDraft.consumed_at.is_(None),
                )
                .values(
                    configuration_snapshot=configuration_snapshot,
                    draft_revision=AnalysisDraft.draft_revision + 1,
                )
                .execution_options(synchronize_session=False)
            )
            if result.rowcount != 1:
                self.db.rollback()
                return False
            self.db.commit()
            self.db.expire_all()
            return True
        except Exception:
            self.db.rollback()
            raise

    def consume_for_start(
        self, *, draft_id: UUID, user_id: UUID, expected_revision: int, now: datetime
    ) -> bool:
        """Fence a start against concurrent updates and duplicate starts; caller owns txn."""
        result = self.db.execute(
            update(AnalysisDraft)
            .where(
                AnalysisDraft.id == draft_id,
                AnalysisDraft.user_id == user_id,
                AnalysisDraft.draft_revision == expected_revision,
                AnalysisDraft.expires_at > now,
                AnalysisDraft.consumed_at.is_(None),
            )
            .values(consumed_at=now)
            .execution_options(synchronize_session=False)
        )
        return result.rowcount == 1
