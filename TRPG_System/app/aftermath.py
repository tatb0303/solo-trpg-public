"""V18 Session Conclusion and Aftermath proposal layer.

This module reads existing runtime records and creates archive/update drafts.
It does not change roll fairness, rules, events, Participant permissions, or AI
runtime behavior. Long-term archive writes happen only after explicit DM
approval.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .case_manager import CaseManager
from .event_engine import EventEngine
from .participants import ParticipantRegistry
from .permissions import AccessContext, DM_HIDDEN, PUBLIC
from .repository import TRPGRepository
from .session_runtime import SessionRuntime
from .storage import append_jsonl, now_text, read_json, read_jsonl, write_json


PENDING = "pending_dm_approval"
APPROVED = "approved"
UNKNOWN = "unknown"


@dataclass
class CharacterUpdateProposal:
    proposal_id: str
    character_id: str
    session_id: str
    case_id: str
    san: int | None = None
    stats: dict[str, Any] = field(default_factory=dict)
    tags_added: list[str] = field(default_factory=list)
    tags_removed: list[str] = field(default_factory=list)
    buffs_debuffs: list[dict[str, Any]] = field(default_factory=list)
    buffs_debuffs_removed: list[str] = field(default_factory=list)
    note: str = ""
    status: str = PENDING

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CharacterUpdateProposal":
        return cls(
            proposal_id=str(data.get("proposal_id", "")),
            character_id=str(data.get("character_id", "")),
            session_id=str(data.get("session_id", "")),
            case_id=str(data.get("case_id", "")),
            san=int(data["san"]) if data.get("san") is not None else None,
            stats=dict(data.get("stats", {})),
            tags_added=[str(item) for item in data.get("tags_added", [])],
            tags_removed=[str(item) for item in data.get("tags_removed", [])],
            buffs_debuffs=[dict(item) for item in data.get("buffs_debuffs", [])],
            buffs_debuffs_removed=[str(item) for item in data.get("buffs_debuffs_removed", [])],
            note=str(data.get("note", "")),
            status=str(data.get("status", PENDING)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "proposal_id": self.proposal_id,
            "proposal_type": "character_update",
            "character_id": self.character_id,
            "session_id": self.session_id,
            "case_id": self.case_id,
            "san": self.san,
            "stats": self.stats,
            "tags_added": self.tags_added,
            "tags_removed": self.tags_removed,
            "buffs_debuffs": self.buffs_debuffs,
            "buffs_debuffs_removed": self.buffs_debuffs_removed,
            "note": self.note,
            "status": self.status,
        }


@dataclass
class NPCUpdateProposal:
    proposal_id: str
    npc_id: str
    session_id: str
    case_id: str
    relation: str = ""
    status_note: str = ""
    note: str = ""
    status: str = PENDING

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "NPCUpdateProposal":
        return cls(
            proposal_id=str(data.get("proposal_id", "")),
            npc_id=str(data.get("npc_id", "")),
            session_id=str(data.get("session_id", "")),
            case_id=str(data.get("case_id", "")),
            relation=str(data.get("relation", "")),
            status_note=str(data.get("status_note", "")),
            note=str(data.get("note", "")),
            status=str(data.get("status", PENDING)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "proposal_id": self.proposal_id,
            "proposal_type": "npc_update",
            "npc_id": self.npc_id,
            "session_id": self.session_id,
            "case_id": self.case_id,
            "relation": self.relation,
            "status_note": self.status_note,
            "note": self.note,
            "status": self.status,
        }


@dataclass
class WorldUpdateProposal:
    proposal_id: str
    session_id: str
    case_id: str
    title: str
    content: str
    category: str = "aftermath"
    entry_id: str = ""
    note: str = ""
    status: str = PENDING

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "WorldUpdateProposal":
        return cls(
            proposal_id=str(data.get("proposal_id", "")),
            session_id=str(data.get("session_id", "")),
            case_id=str(data.get("case_id", "")),
            title=str(data.get("title", "")),
            content=str(data.get("content", "")),
            category=str(data.get("category", "aftermath")),
            entry_id=str(data.get("entry_id", "")),
            note=str(data.get("note", "")),
            status=str(data.get("status", PENDING)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "proposal_id": self.proposal_id,
            "proposal_type": "world_update",
            "session_id": self.session_id,
            "case_id": self.case_id,
            "entry_id": self.entry_id,
            "title": self.title,
            "content": self.content,
            "category": self.category,
            "note": self.note,
            "status": self.status,
        }


@dataclass
class CaseArchiveProposal:
    proposal_id: str
    session_id: str
    case_id: str
    final_status: str = "pending_archive"
    archive_note: str = ""
    status: str = PENDING

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CaseArchiveProposal":
        return cls(
            proposal_id=str(data.get("proposal_id", "")),
            session_id=str(data.get("session_id", "")),
            case_id=str(data.get("case_id", "")),
            final_status=str(data.get("final_status", "pending_archive")),
            archive_note=str(data.get("archive_note", "")),
            status=str(data.get("status", PENDING)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "proposal_id": self.proposal_id,
            "proposal_type": "case_archive",
            "session_id": self.session_id,
            "case_id": self.case_id,
            "final_status": self.final_status,
            "archive_note": self.archive_note,
            "status": self.status,
        }


@dataclass
class SessionConclusion:
    session_id: str
    case_id: str
    title: str
    story_time: str
    participants: list[str]
    final_status: str
    public_summary: str
    dm_hidden_summary: str
    key_player_choices: list[dict[str, Any]]
    important_rolls: list[dict[str, Any]]
    san_changes: list[dict[str, Any]]
    attribute_changes: list[dict[str, Any]]
    tags_added: list[str]
    tags_removed: list[str]
    buffs_debuffs: list[dict[str, Any]]
    npc_status_changes: list[dict[str, Any]]
    world_updates: list[dict[str, Any]]
    unresolved_threads: list[dict[str, Any]]
    luck_summary: dict[str, Any]
    archived_at: str
    character_update_proposals: list[dict[str, Any]] = field(default_factory=list)
    npc_update_proposals: list[dict[str, Any]] = field(default_factory=list)
    world_update_proposals: list[dict[str, Any]] = field(default_factory=list)
    temporary_event_proposals: list[dict[str, Any]] = field(default_factory=list)
    case_archive_proposal: dict[str, Any] = field(default_factory=dict)
    status: str = PENDING

    def to_dict(self, include_hidden: bool = True) -> dict[str, Any]:
        data = {
            "schema_version": "rpg_session_conclusion_v18",
            "session_id": self.session_id,
            "case_id": self.case_id,
            "title": self.title,
            "story_time": self.story_time,
            "participants": self.participants,
            "final_status": self.final_status,
            "public_summary": self.public_summary,
            "key_player_choices": self.key_player_choices,
            "important_rolls": self.important_rolls,
            "san_changes": self.san_changes,
            "attribute_changes": self.attribute_changes,
            "tags_added": self.tags_added,
            "tags_removed": self.tags_removed,
            "buffs_debuffs": self.buffs_debuffs,
            "npc_status_changes": self.npc_status_changes,
            "world_updates": self.world_updates,
            "unresolved_threads": self.unresolved_threads,
            "luck_summary": self.luck_summary,
            "archived_at": self.archived_at,
            "status": self.status,
        }
        if include_hidden:
            data.update(
                {
                    "dm_hidden_summary": self.dm_hidden_summary,
                    "character_update_proposals": self.character_update_proposals,
                    "npc_update_proposals": self.npc_update_proposals,
                    "world_update_proposals": self.world_update_proposals,
                    "temporary_event_proposals": self.temporary_event_proposals,
                    "case_archive_proposal": self.case_archive_proposal,
                }
            )
        return data


class AftermathManager:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.repo = TRPGRepository(root)
        self.runtime = SessionRuntime(root)
        self.participants = ParticipantRegistry(root)
        self.cases = CaseManager(root)
        self.events = EventEngine(root)
        self.dir = root / "aftermath"
        self.path = self.dir / "conclusions.json"

    def ensure(self) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            write_json(self.path, {"schema_version": "rpg_aftermath_v18", "conclusions": [], "created_at": now_text(), "updated_at": now_text()})

    def generate_conclusion(self, session_id: str, dm_participant_id: str, draft: dict[str, Any] | None = None) -> dict[str, Any]:
        self._require_dm_in_session(session_id, dm_participant_id)
        draft = dict(draft or {})
        session = self.runtime.load_session(session_id)
        case_id = str(draft.get("case_id") or session.get("scenario_id", "") or UNKNOWN)
        case = self._load_case_or_unknown(case_id)
        replay = self.runtime.replay(session_id)
        session_rows = self.runtime.sessions.read_session(session_id)
        roll_rows = self._roll_rows(session_id)
        event_states = self._event_states(case_id)
        character_proposals = self._character_proposals(session_id, case_id, draft.get("character_updates", []))
        npc_proposals = self._npc_proposals(session_id, case_id, draft.get("npc_updates", []))
        world_proposals = self._world_proposals(session_id, case_id, draft.get("world_updates", []))
        case_proposal = self._case_archive_proposal(session_id, case_id, draft.get("case_archive", {}))
        conclusion = SessionConclusion(
            session_id=session_id,
            case_id=case_id,
            title=str(draft.get("title") or session.get("title") or case.get("title") or UNKNOWN),
            story_time=str(draft.get("story_time") or UNKNOWN),
            participants=[str(item) for item in session.get("participants", [])],
            final_status=str(draft.get("final_status") or session.get("status") or case.get("status") or UNKNOWN),
            public_summary=str(draft.get("public_summary") or self._summary_from_records(session_rows, public_only=True)),
            dm_hidden_summary=str(draft.get("dm_hidden_summary") or self._summary_from_records(session_rows, public_only=False, hidden_only=True)),
            key_player_choices=self._player_choices(replay),
            important_rolls=self._important_rolls(roll_rows),
            san_changes=self._san_changes(character_proposals),
            attribute_changes=self._attribute_changes(character_proposals),
            tags_added=self._tags(character_proposals, "tags_added"),
            tags_removed=self._tags(character_proposals, "tags_removed"),
            buffs_debuffs=[item for proposal in character_proposals for item in proposal.get("buffs_debuffs", [])],
            npc_status_changes=[dict(item) for item in draft.get("npc_updates", [])],
            world_updates=[dict(item) for item in draft.get("world_updates", [])],
            unresolved_threads=self._unresolved_threads(event_states, case),
            luck_summary=self._luck_summary(roll_rows, draft.get("luck_summary", {})),
            archived_at=str(draft.get("archived_at") or now_text()),
            character_update_proposals=character_proposals,
            npc_update_proposals=npc_proposals,
            world_update_proposals=world_proposals,
            temporary_event_proposals=self._temporary_event_proposals(session_id, case_id),
            case_archive_proposal=case_proposal,
        )
        data = self._data()
        existing = [item for item in data.get("conclusions", []) if str(item.get("session_id", "")) != session_id]
        stored = conclusion.to_dict(include_hidden=True)
        existing.append(stored)
        data["conclusions"] = existing
        self._save(data)
        self.runtime.sessions.record(session_id, "conclusion_draft_generated", {"case_id": case_id}, visibility=DM_HIDDEN, actor=dm_participant_id)
        return stored

    def show_conclusion(self, session_id: str, participant_id: str = "") -> dict[str, Any]:
        conclusion = self._find(session_id)
        include_hidden = bool(participant_id and self.participants.is_dm(participant_id))
        return conclusion if include_hidden else self._public_view(conclusion)

    def approve_character_update(self, session_id: str, proposal_id: str, dm_participant_id: str) -> dict[str, Any]:
        self._require_dm_in_session(session_id, dm_participant_id)
        data, conclusion, proposal = self._proposal(session_id, "character_update_proposals", proposal_id)
        typed = CharacterUpdateProposal.from_dict(proposal)
        if not typed.character_id:
            raise ValueError("character_id is required")
        before = self.repo.load_character(typed.character_id)
        self.repo.update_character_current(
            typed.character_id,
            stats=typed.stats,
            san=typed.san,
            tags_add=typed.tags_added,
            tags_remove=typed.tags_removed,
            status_add=typed.buffs_debuffs,
            status_remove=typed.buffs_debuffs_removed,
            note=typed.note or f"V18 aftermath approval for session {session_id}",
        )
        proposal["status"] = APPROVED
        proposal["approved_by"] = dm_participant_id
        proposal["approved_at"] = now_text()
        self._save(data)
        return {"approved": True, "proposal": proposal, "before": before, "after": self.repo.load_character(typed.character_id)}

    def approve_npc_update(self, session_id: str, proposal_id: str, dm_participant_id: str) -> dict[str, Any]:
        self._require_dm_in_session(session_id, dm_participant_id)
        data, conclusion, proposal = self._proposal(session_id, "npc_update_proposals", proposal_id)
        typed = NPCUpdateProposal.from_dict(proposal)
        if typed.relation:
            self.repo.update_npc_relation(typed.npc_id, typed.relation, typed.note or f"V18 aftermath approval for session {session_id}")
        elif typed.status_note:
            self.repo.append_npc_history(typed.npc_id, {"action": "v18_status_note", "note": typed.status_note})
        else:
            raise ValueError("npc proposal needs relation or status_note")
        proposal["status"] = APPROVED
        proposal["approved_by"] = dm_participant_id
        proposal["approved_at"] = now_text()
        self._save(data)
        return {"approved": True, "proposal": proposal, "npc": self.repo.load_npc(typed.npc_id, include_secret=True)}

    def approve_world_update(self, session_id: str, proposal_id: str, dm_participant_id: str) -> dict[str, Any]:
        self._require_dm_in_session(session_id, dm_participant_id)
        data, conclusion, proposal = self._proposal(session_id, "world_update_proposals", proposal_id)
        typed = WorldUpdateProposal.from_dict(proposal)
        if typed.entry_id:
            self.repo.update_world_entry(typed.entry_id, typed.title, typed.content, typed.category, typed.note or f"V18 aftermath approval for session {session_id}")
            entry_id = typed.entry_id
        else:
            entry_id = self.repo.add_world_entry(typed.title or f"Aftermath {session_id}", typed.content or UNKNOWN, typed.category, source_file=f"session:{session_id}", signature=proposal_id)
        proposal["entry_id"] = entry_id
        proposal["status"] = APPROVED
        proposal["approved_by"] = dm_participant_id
        proposal["approved_at"] = now_text()
        self._save(data)
        return {"approved": True, "proposal": proposal, "world_entry": self.repo.load_world_entry(entry_id)}

    def approve_temporary_event(self, session_id: str, proposal_id: str, dm_participant_id: str) -> dict[str, Any]:
        self._require_dm_in_session(session_id, dm_participant_id)
        if self.runtime.load_session(session_id).get("status") != "ended":
            raise ValueError("temporary event can be promoted only after Session end")
        data, conclusion, proposal = self._proposal(session_id, "temporary_event_proposals", proposal_id)
        case = self.cases.add_event(str(conclusion.get("case_id", "")), str(proposal.get("name", "")),
            str(proposal.get("visibility", PUBLIC)), str(proposal.get("description", "")),
            list(proposal.get("viewers", [])), actor=dm_participant_id)
        permanent = case.get("events", [])[-1]
        self.events.mark_promoted(str(proposal.get("temporary_event_id", "")), str(permanent.get("event_id", "")), dm_participant_id)
        proposal.update({"status": APPROVED, "approved_by": dm_participant_id, "approved_at": now_text(),
            "permanent_event_id": permanent.get("event_id", "")})
        self._save(data)
        self.runtime.sessions.record(session_id, "temporary_event_promoted", {"proposal": proposal}, visibility=DM_HIDDEN, actor=dm_participant_id)
        return {"approved": True, "proposal": proposal, "case": case}

    def archive_case(self, session_id: str, dm_participant_id: str) -> dict[str, Any]:
        self._require_dm_in_session(session_id, dm_participant_id)
        data = self._data()
        conclusion = self._find_in_data(data, session_id)
        proposal = dict(conclusion.get("case_archive_proposal", {}))
        case_id = str(proposal.get("case_id") or conclusion.get("case_id", ""))
        if not case_id or case_id == UNKNOWN:
            raise ValueError("case_id is required to archive a case")
        archived = self.cases.archive_case(case_id, actor=dm_participant_id)
        proposal["status"] = APPROVED
        proposal["approved_by"] = dm_participant_id
        proposal["approved_at"] = now_text()
        conclusion["case_archive_proposal"] = proposal
        conclusion["final_status"] = "archived"
        conclusion["status"] = "case_archived"
        self._save(data)
        self.runtime.sessions.record(session_id, "conclusion_case_archived", {"case_id": case_id}, visibility=DM_HIDDEN, actor=dm_participant_id)
        from .session_archive import SessionArchiveService
        finalized_sessions = SessionArchiveService(self.root).finalize_case(case_id, dm_participant_id)
        return {"archived": True, "case": archived, "proposal": proposal, "finalized_sessions": finalized_sessions}

    def _require_dm_in_session(self, session_id: str, participant_id: str) -> None:
        if not participant_id or not self.participants.is_dm(participant_id):
            raise PermissionError("only DM participants can manage conclusions")
        state = self.runtime._get_state(session_id)
        if participant_id not in state.get("participants", []):
            raise ValueError(f"DM participant is not in session: {participant_id}")

    def _data(self) -> dict[str, Any]:
        self.ensure()
        data = read_json(self.path, {"schema_version": "rpg_aftermath_v18", "conclusions": []})
        data.setdefault("schema_version", "rpg_aftermath_v18")
        data.setdefault("conclusions", [])
        return data

    def _save(self, data: dict[str, Any]) -> None:
        data["updated_at"] = now_text()
        write_json(self.path, data)

    def _find(self, session_id: str) -> dict[str, Any]:
        return self._find_in_data(self._data(), session_id)

    def _find_in_data(self, data: dict[str, Any], session_id: str) -> dict[str, Any]:
        for item in data.get("conclusions", []):
            if str(item.get("session_id", "")) == session_id:
                return item
        raise ValueError(f"conclusion not found: {session_id}")

    def _proposal(self, session_id: str, key: str, proposal_id: str) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        data = self._data()
        conclusion = self._find_in_data(data, session_id)
        for proposal in conclusion.get(key, []):
            if str(proposal.get("proposal_id", "")) == proposal_id:
                if proposal.get("status") == APPROVED:
                    raise ValueError(f"proposal already approved: {proposal_id}")
                return data, conclusion, proposal
        raise ValueError(f"proposal not found: {proposal_id}")

    def _public_view(self, conclusion: dict[str, Any]) -> dict[str, Any]:
        allowed = {key: conclusion.get(key) for key in ("schema_version", "session_id", "case_id", "title", "final_status", "public_summary", "archived_at")}
        return {**allowed, "luck_summary": conclusion.get("luck_summary", {})}

    def _load_case_or_unknown(self, case_id: str) -> dict[str, Any]:
        if not case_id or case_id == UNKNOWN:
            return {}
        try:
            return self.cases.load_case(case_id, DM_HIDDEN)
        except Exception:
            return {}

    def _roll_rows(self, session_id: str) -> list[dict[str, Any]]:
        return [item for item in read_jsonl(self.root / "random" / "roll_records.jsonl") if str(item.get("session_id", "")) == session_id]

    def _event_states(self, case_id: str) -> list[dict[str, Any]]:
        try:
            return [item for item in self.events.event_states() if not case_id or str(item.get("definition", {}).get("scenario_id", "")) == case_id]
        except Exception:
            return []

    def _summary_from_records(self, rows: list[dict[str, Any]], public_only: bool = False, hidden_only: bool = False) -> str:
        picked: list[str] = []
        for item in rows:
            visibility = str(item.get("visibility", PUBLIC))
            if public_only and visibility == DM_HIDDEN:
                continue
            if hidden_only and visibility != DM_HIDDEN:
                continue
            payload = item.get("payload", {}) if isinstance(item.get("payload"), dict) else {}
            text = str(payload.get("message") or payload.get("note") or payload.get("intent") or "")
            if text:
                picked.append(text)
        return " | ".join(picked[-5:]) if picked else UNKNOWN

    def _player_choices(self, replay: dict[str, Any]) -> list[dict[str, Any]]:
        choices = []
        for record in replay.get("records", []):
            payload = dict(record.get("payload", {}))
            request = dict(payload.get("action_request", {}) or payload.get("request", {}) or {})
            if request.get("intent"):
                choices.append({"time": record.get("time", ""), "actor_id": request.get("actor_id", ""), "intent": request.get("intent", ""), "queue_id": payload.get("queue_id", "")})
        return choices or [{"status": UNKNOWN}]

    def _important_rolls(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        result = []
        for item in rows:
            if item.get("record_type") in {"check_result", "luck_check_result"}:
                result.append(
                    {
                        "time": item.get("time", ""),
                        "record_type": item.get("record_type", ""),
                        "check_type": item.get("check_type", ""),
                        "actor_id": item.get("actor_id", ""),
                        "stat": item.get("stat", ""),
                        "purpose": item.get("purpose", ""),
                        "classification": item.get("classification", {}),
                        "random_source": item.get("random_source", ""),
                    }
                )
        return result or [{"status": UNKNOWN}]

    def _luck_summary(self, rows: list[dict[str, Any]], draft: dict[str, Any]) -> dict[str, Any]:
        summary = dict(draft or {})
        session_luck = [item for item in rows if item.get("record_type") == "session_luck"]
        luck_checks = [item for item in rows if item.get("record_type") == "luck_check_result"]
        if session_luck:
            summary.setdefault("session_luck", session_luck[-1].get("result"))
        if luck_checks:
            summary.setdefault("key_luck_results", self._important_rolls(luck_checks))
        summary.setdefault("luck_change", UNKNOWN)
        summary.setdefault("visibility_note", "Luck is public only in conclusion; hidden thresholds stay out of live player flow.")
        return summary

    def _unresolved_threads(self, states: list[dict[str, Any]], case: dict[str, Any]) -> list[dict[str, Any]]:
        rows = []
        for item in states:
            state = item.get("state", {})
            if state.get("status") != "resolved":
                rows.append({"event_id": state.get("definition_id", ""), "status": state.get("status", UNKNOWN)})
        for event in case.get("events", []):
            if event.get("visibility") == DM_HIDDEN:
                rows.append({"event_id": event.get("event_id", ""), "status": "dm_hidden_pending"})
        return rows or [{"status": "pending"}]

    def _temporary_event_proposals(self, session_id: str, case_id: str) -> list[dict[str, Any]]:
        rows = []
        for definition in self.events.definitions(AccessContext(role=DM_HIDDEN)):
            metadata = dict(definition.get("metadata", {}))
            if not metadata.get("temporary") or str(metadata.get("session_id", "")) != str(session_id):
                continue
            rows.append({"proposal_id": f"temporary_event:{definition.get('id','')}",
                "temporary_event_id": definition.get("id", ""), "session_id": session_id, "case_id": case_id,
                "name": definition.get("name", ""), "description": definition.get("description", ""),
                "visibility": definition.get("visibility", PUBLIC), "viewers": list(definition.get("viewers", [])),
                "status": APPROVED if metadata.get("promotion_status") == "promoted" else PENDING,
                "permanent_event_id": metadata.get("permanent_event_id", "")})
        return rows

    def _character_proposals(self, session_id: str, case_id: str, items: Any) -> list[dict[str, Any]]:
        proposals = []
        for index, item in enumerate(items or [], start=1):
            data = dict(item)
            proposals.append(
                CharacterUpdateProposal.from_dict(
                    {
                        **data,
                        "proposal_id": data.get("proposal_id") or f"character_update_{index:04d}",
                        "session_id": session_id,
                        "case_id": case_id,
                    }
                ).to_dict()
            )
        return proposals

    def _npc_proposals(self, session_id: str, case_id: str, items: Any) -> list[dict[str, Any]]:
        proposals = []
        for index, item in enumerate(items or [], start=1):
            data = dict(item)
            proposals.append(NPCUpdateProposal.from_dict({**data, "proposal_id": data.get("proposal_id") or f"npc_update_{index:04d}", "session_id": session_id, "case_id": case_id}).to_dict())
        return proposals

    def _world_proposals(self, session_id: str, case_id: str, items: Any) -> list[dict[str, Any]]:
        proposals = []
        for index, item in enumerate(items or [], start=1):
            data = dict(item)
            proposals.append(WorldUpdateProposal.from_dict({**data, "proposal_id": data.get("proposal_id") or f"world_update_{index:04d}", "session_id": session_id, "case_id": case_id}).to_dict())
        return proposals

    def _case_archive_proposal(self, session_id: str, case_id: str, item: Any) -> dict[str, Any]:
        data = dict(item or {})
        return CaseArchiveProposal.from_dict({**data, "proposal_id": data.get("proposal_id") or "case_archive_0001", "session_id": session_id, "case_id": case_id}).to_dict()

    def _san_changes(self, proposals: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [{"character_id": item.get("character_id", ""), "san": item.get("san")} for item in proposals if item.get("san") is not None] or [{"status": UNKNOWN}]

    def _attribute_changes(self, proposals: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [{"character_id": item.get("character_id", ""), "stats": item.get("stats", {})} for item in proposals if item.get("stats")] or [{"status": UNKNOWN}]

    def _tags(self, proposals: list[dict[str, Any]], key: str) -> list[str]:
        result: list[str] = []
        for item in proposals:
            result.extend(str(value) for value in item.get(key, []) if str(value))
        return result
