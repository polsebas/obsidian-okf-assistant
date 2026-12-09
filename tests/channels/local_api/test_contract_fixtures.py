"""M6-T1: los fixtures canónicos deserializan en los DTOs."""

from __future__ import annotations

import json
from pathlib import Path

from pydantic import BaseModel

from obsidian_okf_assistant.channels.local_api.schemas import (
    ApprovalCardDTO,
    ErrorDTO,
    SyncReportDTO,
    TurnResponseDTO,
)

_ROOT = Path(__file__).resolve().parents[3] / "shared" / "fixtures"
_MODELS: dict[str, type[BaseModel]] = {
    "approval_card.json": ApprovalCardDTO,
    "turn_response.json": TurnResponseDTO,
    "sync_report.json": SyncReportDTO,
    "error_response.json": ErrorDTO,
}


def test_fixtures_match_the_frozen_dtos() -> None:
    for name, model in _MODELS.items():
        payload = json.loads((_ROOT / name).read_text(encoding="utf-8"))
        parsed = model.model_validate(payload)
        again = model.model_validate(parsed.model_dump())
        assert again == parsed
    card = ApprovalCardDTO.model_validate(
        json.loads((_ROOT / "approval_card.json").read_text(encoding="utf-8"))
    )
    turn = TurnResponseDTO.model_validate(
        json.loads((_ROOT / "turn_response.json").read_text(encoding="utf-8"))
    )
    report = SyncReportDTO.model_validate(
        json.loads((_ROOT / "sync_report.json").read_text(encoding="utf-8"))
    )
    error = ErrorDTO.model_validate(
        json.loads((_ROOT / "error_response.json").read_text(encoding="utf-8"))
    )
    assert card.command_id == "write-1"
    assert turn.cards[0].command_id == card.command_id
    assert turn.sources[0].kind == "passage"
    assert turn.pruning.used_bm25_fallback is False
    assert report.added == 1
    assert error.code == "CONFLICT"
