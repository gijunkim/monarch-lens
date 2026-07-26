"""Encrypted local proposal ledger for approval-gated future changes."""

from money_agent.proposals.repository import (
    ProposalError,
    ProposalEvent,
    ProposalRecord,
    ProposalRepository,
)

__all__ = ["ProposalError", "ProposalEvent", "ProposalRecord", "ProposalRepository"]
