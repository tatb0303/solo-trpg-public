"""Autonomous AI DM, rule snapshot, host boundary, and tool-loop regression."""
from __future__ import annotations

import json, sys, tempfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path: sys.path.insert(0, str(PROJECT_ROOT))

from launcher import initialize_playtest_environment
from TRPG_System.api.server import TRPGApi
from TRPG_System.app.ai_dm_autonomy import AutonomousDM
from TRPG_System.app.event_engine import EventEngine
from TRPG_System.app.permissions import AccessContext, DM_HIDDEN
from TRPG_System.app.ai_provider import MockProvider, ProviderResult
from TRPG_System.app.ai_runtime import AIRuntime
from TRPG_System.app.rule_snapshots import DM_RULES, PLAYER_RULES, RuleSnapshotStore
from TRPG_System.app.repository import TRPGRepository
from TRPG_System.app.storage import read_jsonl

STATS = {"STR":2,"DEX":2,"OBS":3,"IDEA":2,"WILL":3,"SOC":2,"TALENT":2}

def check(value, message):
    if not value: raise AssertionError(message)

class SequenceProvider:
    provider_id="sequence"; provider_type="mock"; dry_run=True
    def __init__(self, values): self.values=list(values); self.index=0
    def is_configured(self): return True
    def generate(self, prompt):
        value=self.values[min(self.index,len(self.values)-1)]; self.index+=1
        if callable(value): value=value(prompt)
        return ProviderResult(self.provider_id,self.provider_type,True,True,json.dumps(value),{"mode":"sequence"})

def decision(kind, payload=None, next_step="wait_for_players"):
    return {"response_type":"dm_decision","decision":{"type":kind,"payload":payload or {},"next":next_step}}

def main():
    with tempfile.TemporaryDirectory(prefix="trpg_ai_dm_auto_") as temp:
        root=Path(temp)/"TRPG_System"; initialize_playtest_environment(root)
        rules=RuleSnapshotStore(root).import_files(PLAYER_RULES,DM_RULES)
        check(rules["snapshots"]["player"]["paragraph_count"]==22 and rules["snapshots"]["dm"]["paragraph_count"]==27,"rule snapshot incomplete")
        player_rules = RuleSnapshotStore(root).prompt_rules("player")
        check("dm" not in player_rules["rules"],"DM rules leaked to AI player")
        check(player_rules["runtime_rule_overrides"]["d100_threshold"] == "20 + 属性×10 + 情境修正" and
              "最终阈值 = 30 + 属性 × 10 + 情境修正" not in player_rules["rules"]["player"]["full_text"],
              "AI rules retained the obsolete D100 base threshold")
        api=TRPGApi(root)
        dm_user=api.lobby_create_user({"display_name":"Admin"})["user"]
        dm=api.lobby_create_identity({"user_id":dm_user["user_id"],"role":"dm"})
        dm_id=dm["participant"]["participant_id"]
        player_user=api.lobby_create_user({"display_name":"Player"})["user"]
        player=api.lobby_create_identity({"user_id":player_user["user_id"],"role":"player"})
        player_id=player["participant"]["participant_id"]
        char=api.lobby_player_create_character({"user_id":player_user["user_id"],"participant_id":player_id,
            "name":"Mira","gender":"female","age":30,"identity":"investigator","appearance":"coat","stats":STATS})["character"]
        character_id=char["id"]
        case=api.lobby_dm_create_case({"user_id":dm_user["user_id"],"participant_id":dm_id,"title":"Autonomy Case","public_intro":"A sealed archive opens."})["case"]
        targeted_event=api.add_case_event(case["case_id"],{"participant_id":dm_id,"name":"Targeted Signal","description":"Only Mira receives it.","visibility":"player","viewers":[player_id]})["case"]["events"][-1]
        hidden_event=api.add_case_event(case["case_id"],{"participant_id":dm_id,"name":"Hidden Mechanism","description":"DM secret.","visibility":"dm_hidden"})["case"]["events"][-1]
        check(len(api.cases.load_case(case["case_id"])["events"])==2,"case events were not saved")
        human_room=api.room_create({"user_id":dm_user["user_id"],"participant_id":dm_id,"title":"Human Prepared",
            "description":"standby AI","case_id":case["case_id"],"max_players":2,"public_recruiting":False,"host_mode":"human"})["room"]
        standby=api.create_ai_participant({"user_id":dm_user["user_id"],"dm_participant_id":dm_id,
            "room_id":human_room["room_id"],"participant_type":"ai_dm","display_name":"Standby AI DM",
            "provider_profile_id":"mock","operation_id":"standby-human-room"})
        check(standby["room"]["host_mode"]=="human" and not standby["handoff"],"pre-start Human DM Room was taken over by standby AI")
        room=api.room_create({"user_id":dm_user["user_id"],"participant_id":dm_id,"title":"AI Hosted","description":"test",
            "case_id":case["case_id"],"max_players":2,"public_recruiting":True,"host_mode":"ai"})["room"]
        room_id=room["room_id"]; api.room_recruit(room_id,{"user_id":dm_user["user_id"],"participant_id":dm_id})
        ai=api.create_ai_participant({"user_id":dm_user["user_id"],"dm_participant_id":dm_id,"room_id":room_id,
            "participant_type":"ai_dm","display_name":"Sole AI DM","provider_profile_id":"mock"})["participant"]
        ai_dm_id=ai["participant_id"]
        api.room_join(room_id,{"user_id":player_user["user_id"],"participant_id":player_id,"character_id":character_id})
        api.room_approve(room_id,{"user_id":dm_user["user_id"],"participant_id":dm_id,"player_participant_id":player_id})
        started=api.room_start(room_id,{"user_id":dm_user["user_id"],"participant_id":dm_id})
        session_id=started["session"]["session_id"]
        check(len(started.get("events",[]))==2,f"case start did not define events: {started.get('events')}")
        check(len(EventEngine(root).definitions(AccessContext(role=DM_HIDDEN)))==2,"event definitions disappeared during room start")
        check(started["session"]["active_dm_id"]==ai_dm_id and started["session"]["dm_mode"]=="ai","AI DM was not activated at start")
        check(started["opening"]["status"]=="completed","AI DM did not publish an autonomous opening")
        auto=AutonomousDM(root)
        context=auto._compact_context(session_id,{})
        check(any(item.get("id")==targeted_event["event_id"] for item in context["available_events"]),"AI DM context omitted available case events")
        temporary=auto._execute(session_id,ai_dm_id,{"type":"create_event","payload":{"name":"Improvised Whisper","description":"A one-session clue created by AI DM.","visibility":"player","viewers":[player_id]}})
        check(temporary["event"]["metadata"]["temporary"] is True and temporary["event"]["metadata"]["session_id"]==session_id,"AI DM temporary event metadata missing")
        available=next(item for item in context["available_events"] if item.get("id")==targeted_event["event_id"])
        check([item["participant_id"] for item in available["eligible_viewers"]]==[player_id],"AI DM did not receive eligible event viewers")
        targeted_result=auto._execute(session_id,ai_dm_id,{"type":"trigger_event","payload":{"event_id":targeted_event["event_id"],"viewers":[player_id]}})
        check(targeted_result["result"]["event"]["state"]["viewers"]==[player_id],"AI DM viewer choice was not fixed to event runtime state")
        leaked=auto._event_visibility_gate({"type":"public_narration","payload":{"text":"leak"}},targeted_result)
        check(leaked.get("error_code")=="event_visibility_leak",f"targeted event allowed public narration: {targeted_result}")
        allowed=auto._event_visibility_gate({"type":"private_feedback","payload":{"target_participant_id":player_id}},targeted_result)
        check(not allowed,"targeted event rejected an authorized player")
        hidden_result=auto._execute(session_id,ai_dm_id,{"type":"trigger_event","payload":{"event_id":hidden_event["event_id"]}})
        check(auto._event_visibility_gate({"type":"private_feedback","payload":{"target_participant_id":player_id}},hidden_result).get("error_code")=="event_visibility_leak","DM-only event leaked to player")
        foreign=EventEngine(root).define_event("Foreign","another_case",event_id="foreign_event")
        try:
            auto._execute(session_id,ai_dm_id,{"type":"trigger_event","payload":{"event_id":foreign["id"]}})
            raise AssertionError("AI DM triggered an event from another case")
        except PermissionError: pass
        try:
            api.submit_dm_action({"session_id":session_id,"participant_id":dm_id,"controller_type":"human_dm_controller","action_type":"public_narration","content":"override"})
            raise AssertionError("human DM override accepted")
        except PermissionError: pass
        action=api.submit_action({"session_id":session_id,"participant_id":player_id,"actor_type":"character","actor_id":character_id,
            "action_type":"inspect","intent":"Inspect the archive seal.","visibility":"public"})
        check(action["ai_round"]["status"]=="completed","player action did not trigger autonomous DM")
        bad=AutonomousDM(root,AIRuntime(root,MockProvider(response_override="[]"))).run(session_id,{"event_id":"bad-array","event_type":"test","payload":{}})
        check(bad["status"]=="blocked" and bad["steps"][-1]["error"]["error_code"]=="invalid_json_shape","array output was not diagnosed")
        sequence=SequenceProvider([decision("perform_check",{"actor_id":character_id,"stat":"OBS","situational_modifier":0,"purpose":"Inspect seal"},"continue"),decision("public_narration",{"text":"The seal reveals a hidden date."})])
        checked=AutonomousDM(root,AIRuntime(root,sequence)).run(session_id,{"event_id":"check-flow","event_type":"test","payload":{}})
        check(checked["status"]=="completed" and checked["steps"][0]["tool_result"]["random_source"].endswith("roll_d100"),"AI DM check bypassed random core")
        required_event={"event_id":"required-q1","event_type":"player_action","actor":player_id,"payload":{
            "queue_id":"required-q1","action_request":{"participant_id":player_id,"actor_id":character_id,
                "intent":"Observe the visitor.","visibility":"player","requested_check":{"requested":True,"stat":"OBS","situational_modifier":0}}}}
        gated_provider=SequenceProvider([
            decision("public_narration",{"text":"Premature identity reveal."}),
            decision("perform_check",{"actor_id":character_id,"stat":"OBS","situational_modifier":25},"wait_for_players"),
            lambda prompt: decision("public_narration",{"text":"The completed observation check determines what is visible.",
                "outcome":prompt["runtime_event"]["resolution_state"]["check_result"]["classification"]["outcome"],
                "information_effect":"truth" if prompt["runtime_event"]["resolution_state"]["check_result"]["classification"]["outcome"] in {"success","critical_success"} else "no_result"})])
        gated=AutonomousDM(root,AIRuntime(root,gated_provider)).run(session_id,required_event)
        check(gated["status"]=="completed","required check flow did not complete")
        check(gated["gate_rejections"][0]["error"]["error_code"]=="required_check_pending","premature narration was not gated")
        check(gated["steps"][1]["tool_result"]["queue_id"]=="required-q1","required check was not linked to queue")
        check(gated["steps"][1]["tool_result"]["situational_modifier"]==0,"model overrode requested modifier")
        public_messages=[row for row in read_jsonl(root/"sessions"/f"{session_id}.jsonl")
            if row.get("entry_type")=="dm_public_narration" and "Premature identity reveal" in json.dumps(row)]
        check(not public_messages,"rejected narration leaked into replay")
        before=len([row for row in read_jsonl(root/"random"/"roll_records.jsonl")
            if row.get("record_type")=="check_result" and row.get("queue_id")=="required-q1"])
        retry_event={**required_event,"event_id":"required-q1-retry"}
        reused=AutonomousDM(root,AIRuntime(root,SequenceProvider([
            lambda prompt: decision("public_narration",{"text":"Reused result narration.",
                "outcome":prompt["runtime_event"]["resolution_state"]["check_result"]["classification"]["outcome"],
                "information_effect":"truth" if prompt["runtime_event"]["resolution_state"]["check_result"]["classification"]["outcome"] in {"success","critical_success"} else "no_result"})]))).run(session_id,retry_event)
        after=len([row for row in read_jsonl(root/"random"/"roll_records.jsonl")
            if row.get("record_type")=="check_result" and row.get("queue_id")=="required-q1"])
        check(reused["status"]=="completed" and before==after==1,"queue retry produced a duplicate check")
        dm=AutonomousDM(root)
        for outcome,effect in (("critical_success","extra_truth"),("success","truth"),("failure","no_result"),("critical_failure","misinformation")):
            result={"classification":{"outcome":outcome}}
            accepted=dm._check_gate({"type":"public_narration","payload":{"outcome":outcome,"information_effect":effect}}, {"status":"completed"}, result)
            check(not accepted,f"valid information policy rejected: {outcome}")
        forbidden=dm._check_gate({"type":"public_narration","payload":{"outcome":"failure","information_effect":"truth"}}, {"status":"completed"}, {"classification":{"outcome":"failure"}})
        check(forbidden.get("error_code")=="check_information_effect_forbidden","ordinary failure accepted success information")
        endless=SequenceProvider([decision("public_narration",{"text":"Continue."},"continue")])
        limited=AutonomousDM(root,AIRuntime(root,endless)).run(session_id,{"event_id":"step-limit","event_type":"test","payload":{}})
        check(limited["status"]=="forced_wait" and len([x for x in limited["steps"] if x.get("decision")])==3,"three-step limit failed")
        continuity=api.autonomous_dm._session_continuity(session_id)
        check(continuity["session_id"]==session_id and continuity["recent_semantic_records"],"handoff continuity omitted Session history")
        check(any(row["entry_type"]=="dm_public_narration" for row in continuity["recent_semantic_records"]),"continuity omitted DM narration")
        replacement_payload={"user_id":dm_user["user_id"],"dm_participant_id":dm_id,"room_id":room_id,
            "participant_type":"ai_dm","display_name":"Replacement AI DM","provider_profile_id":"mock",
            "operation_id":"replace-ai-dm-once"}
        replacement=api.create_ai_participant(replacement_payload)
        replacement_id=replacement["participant"]["participant_id"]
        check(replacement["handoff"].get("status") in {"completed","forced_wait"},"replacement AI DM did not run a continuation")
        state=api.runtime._get_state(session_id)
        check(state["active_dm_id"]==replacement_id and state["dm_mode"]=="ai","replacement AI DM did not become active")
        check(ai_dm_id not in state["participants"],"previous AI DM remained an active Session participant")
        room_after=api.rooms.get_room(room_id,dm_user["user_id"],dm_id)
        old_membership=next(m for m in room_after["memberships"] if m["participant_id"]==ai_dm_id)
        check(old_membership["status"]=="replaced" and old_membership["replaced_by"]==replacement_id,"previous AI DM membership was not retired")
        handoffs_before=len([row for row in read_jsonl(root/"sessions"/f"{session_id}.jsonl") if row.get("entry_type")=="ai_dm_handoff"])
        retried=api.create_ai_participant(replacement_payload)
        handoffs_after=len([row for row in read_jsonl(root/"sessions"/f"{session_id}.jsonl") if row.get("entry_type")=="ai_dm_handoff"])
        check(retried["idempotent"] is True and retried["participant"]["participant_id"]==replacement_id,"handoff retry created a duplicate AI DM")
        check(handoffs_before==handoffs_after==1,"handoff retry generated duplicate continuation")
        extra_char_id=TRPGRepository(root).create_character("Tess", {"stats":STATS})
        added_player=api.create_ai_participant({"user_id":dm_user["user_id"],"dm_participant_id":dm_id,"room_id":room_id,
            "participant_type":"ai_player","display_name":"Late AI Player","provider_profile_id":"mock",
            "character_id":extra_char_id,"operation_id":"late-ai-player"})
        check(added_player["participant"]["participant_id"] in api.runtime._get_state(session_id)["participants"],"running AI Player did not join Session")
        check(api.runtime._get_state(session_id)["active_dm_id"]==replacement_id,"running AI Player changed active DM")
        providers=api.ai_providers()["providers"]
        mock_provider=next(item for item in providers if item["provider_id"]=="mock")
        check(mock_provider["shared_connection"] is True and mock_provider["bound_participant_count"]>=4,"shared Provider binding count is incorrect")
        reused_dm=api.create_ai_participant({"mode":"existing","user_id":dm_user["user_id"],"dm_participant_id":dm_id,
            "room_id":room_id,"participant_type":"ai_dm","existing_participant_id":standby["participant"]["participant_id"],
            "operation_id":"reuse-standby-dm"})
        standby_id=standby["participant"]["participant_id"]
        check(reused_dm["participant"]["participant_id"]==standby_id and api.runtime._get_state(session_id)["active_dm_id"]==standby_id,
            "existing AI DM did not take over running Session")
        switched_back=api.create_ai_participant({"mode":"existing","user_id":dm_user["user_id"],"dm_participant_id":dm_id,
            "room_id":room_id,"participant_type":"ai_dm","existing_participant_id":replacement_id,
            "operation_id":"switch-back-replaced-dm"})
        check(switched_back["participant"]["participant_id"]==replacement_id and api.runtime._get_state(session_id)["active_dm_id"]==replacement_id,
            "replaced AI DM could not be reactivated")
        reusable_char_id=TRPGRepository(root).create_character("Reusable", {"stats":STATS})
        prepared_player=api.create_ai_participant({"user_id":dm_user["user_id"],"dm_participant_id":dm_id,
            "room_id":human_room["room_id"],"participant_type":"ai_player","display_name":"Prepared AI Player",
            "provider_profile_id":"mock","character_id":reusable_char_id,"operation_id":"prepared-ai-player"})
        reused_player=api.create_ai_participant({"mode":"existing","user_id":dm_user["user_id"],"dm_participant_id":dm_id,
            "room_id":room_id,"participant_type":"ai_player","existing_participant_id":prepared_player["participant"]["participant_id"],
            "operation_id":"reuse-prepared-player"})
        check(reused_player["participant"]["participant_id"]==prepared_player["participant"]["participant_id"],"existing AI Player was duplicated")
        check(api.runtime._get_state(session_id)["active_dm_id"]==replacement_id,"existing AI Player changed active DM")
        available=api.ai_available_participants(dm_user["user_id"],dm_id,human_room["room_id"])["participants"]
        busy=next(item for item in available if item["participant_id"]==prepared_player["participant"]["participant_id"])
        check(busy["eligible"] is False and "运行中房间" in busy["reason"],"running Session conflict was not reported")
        try:
            api.create_ai_participant({"mode":"existing","user_id":dm_user["user_id"],"dm_participant_id":dm_id,
                "room_id":human_room["room_id"],"participant_type":"ai_player",
                "existing_participant_id":prepared_player["participant"]["participant_id"],"operation_id":"busy-reuse-rejected"})
            raise AssertionError("AI active in another running Session was accepted")
        except ValueError: pass
        api.room_recruit(human_room["room_id"],{"user_id":dm_user["user_id"],"participant_id":dm_id})
        try:
            api.room_start(human_room["room_id"],{"user_id":dm_user["user_id"],"participant_id":dm_id})
            raise AssertionError("Room start accepted AI active in another RUNNING Room")
        except ValueError as exc:
            check("already active" in str(exc),"Room start did not report running AI conflict")
        conclude_payload={"reason":"The archive mystery is resolved by the players' final choice.","draft":{
            "public_summary":"The investigators resolve the sealed archive mystery.",
            "dm_hidden_summary":"The remaining secret is retained for Human DM review.",
            "character_updates":[{"character_id":character_id,"tags_added":["archive_resolved"],
                "note":"Pending AI conclusion proposal"}]}}
        valid_conclusion=decision("conclude_session",conclude_payload)["decision"]
        check(not auto._conclusion_gate(valid_conclusion,{"event_type":"player_action"},{},None,session_id,{}),
              "valid narrative conclusion was rejected")
        check(auto._conclusion_gate(valid_conclusion,{"event_type":"session_opening"},{},None,session_id,{})["error_code"]=="conclusion_trigger_forbidden",
              "Session opening allowed autonomous conclusion")
        check(auto._conclusion_gate(valid_conclusion,{"event_type":"ai_dm_handoff"},{},None,session_id,{})["error_code"]=="conclusion_trigger_forbidden",
              "AI handoff allowed autonomous conclusion")
        check(auto._conclusion_gate(valid_conclusion,{"event_type":"player_action"},{"status":"pending"},None,session_id,{})["error_code"]=="conclusion_required_check_pending",
              "pending required check allowed autonomous conclusion")
        missing_reason=decision("conclude_session",{"draft":{"public_summary":"done"}})["decision"]
        check(auto._conclusion_gate(missing_reason,{"event_type":"player_action"},{},None,session_id,{})["error_code"]=="conclusion_reason_required",
              "conclusion without reason was accepted")
        missing_summary=decision("conclude_session",{"reason":"resolved","draft":{}})["decision"]
        check(auto._conclusion_gate(missing_summary,{"event_type":"player_action"},{},None,session_id,{})["error_code"]=="conclusion_public_summary_required",
              "conclusion without public summary was accepted")
        check(auto._conclusion_gate(valid_conclusion,{"event_type":"player_action"},{},None,session_id,
              {"operation":"dm_player_action_request"})["error_code"]=="conclusion_tool_step_pending",
              "unfinished request_player_action tool step allowed conclusion")
        queued=api.runtime.enqueue_action(session_id,{"participant_id":player_id,"actor_type":"character",
            "actor_id":character_id,"action_type":"wait","intent":"Wait for a reply.","visibility":"public"})
        check(auto._conclusion_gate(valid_conclusion,{"event_type":"player_action"},{},None,session_id,{})["error_code"]=="conclusion_actions_pending",
              "queued player action allowed conclusion")
        api.runtime.reject_action(session_id,queued["queue_id"],"gate regression cleanup",replacement_id)
        recovered=AutonomousDM(root,AIRuntime(root,SequenceProvider([
            decision("conclude_session",{"draft":{"public_summary":"too early"}}),
            decision("public_narration",{"text":"The story remains open; await the players."})
        ]))).run(session_id,{"event_id":"rejected-conclusion-recovers","event_type":"player_action","payload":{}})
        check(recovered["status"]=="completed" and recovered["gate_rejections"][0]["error"]["error_code"]=="conclusion_reason_required",
              "AI could not recover from a rejected early conclusion")
        api.autonomous_dm=AutonomousDM(root,AIRuntime(root,SequenceProvider([decision("conclude_session",conclude_payload)])))
        concluded_action=api.submit_action({"session_id":session_id,"participant_id":player_id,
            "actor_type":"character","actor_id":character_id,"action_type":"decide",
            "intent":"Seal the archive and publish the final finding.","visibility":"public"})
        check(concluded_action["ai_round"]["status"]=="completed","player action did not trigger AI conclusion")
        conclusion=api.aftermath.show_conclusion(session_id,dm_id)
        ended_state=api.runtime._get_state(session_id)
        ended_room=next(item for item in api.rooms._data()["rooms"] if item.get("session_id")==session_id)
        ended_members=[item for item in api.rooms._data()["memberships"] if item.get("room_id")==room_id]
        check(ended_state["status"]=="ended" and ended_room["status"]=="ENDED" and
              all(item["status"] in {"ended","replaced"} for item in ended_members),
              "AI conclusion did not atomically close Session, Room, and memberships")
        check(character_id not in api.participants.get(player_id).controlled_character_ids,
              "AI conclusion did not release the Human Player Character binding")
        pending_character=conclusion["character_update_proposals"][0]
        check(pending_character["status"]=="pending_dm_approval" and
              "archive_resolved" not in TRPGRepository(root).load_character(character_id)["current"].get("tags",[]),
              "AI conclusion auto-approved a permanent Character update")
        check(conclusion["case_archive_proposal"]["status"]=="pending_dm_approval" and
              api.cases.load_case(case["case_id"]).get("status")!="archived",
              "AI conclusion auto-archived its Case")
        proposal=next(item for item in conclusion["temporary_event_proposals"] if item["temporary_event_id"]==temporary["event"]["id"])
        api.enforce_ai_host_boundary("/api/conclusion-approve-temporary-event",{"session_id":session_id,"participant_id":dm_id})
        before=len(api.cases.load_case(case["case_id"])["events"])
        promoted=api.aftermath.approve_temporary_event(session_id,proposal["proposal_id"],dm_id)
        check(len(promoted["case"]["events"])==before+1 and promoted["proposal"]["status"]=="approved","Human DM did not promote temporary event")
        api.autonomous_dm=AutonomousDM(root)
        message_case=api.lobby_dm_create_case({"user_id":dm_user["user_id"],"participant_id":dm_id,
            "title":"Message Conclusion Case","public_intro":"A final exchange."})["case"]
        message_char=api.lobby_player_create_character({"user_id":player_user["user_id"],"participant_id":player_id,
            "name":"Mira II","gender":"female","age":30,"identity":"investigator","appearance":"coat","stats":STATS})["character"]
        message_room=api.room_create({"user_id":dm_user["user_id"],"participant_id":dm_id,
            "title":"Message Hosted","description":"message trigger","case_id":message_case["case_id"],
            "max_players":2,"public_recruiting":False,"host_mode":"ai"})["room"]
        message_room_id=message_room["room_id"]
        api.room_recruit(message_room_id,{"user_id":dm_user["user_id"],"participant_id":dm_id})
        message_ai_dm=api.create_ai_participant({"user_id":dm_user["user_id"],"dm_participant_id":dm_id,
            "room_id":message_room_id,"participant_type":"ai_dm","display_name":"Message AI DM",
            "provider_profile_id":"mock","operation_id":"message-ai-dm"})["participant"]
        target_char_id=TRPGRepository(root).create_character("Message Target",{"stats":STATS})
        message_target=api.create_ai_participant({"user_id":dm_user["user_id"],"dm_participant_id":dm_id,
            "room_id":message_room_id,"participant_type":"ai_player","display_name":"Message Target",
            "provider_profile_id":"mock","character_id":target_char_id,"operation_id":"message-ai-player"})["participant"]
        api.room_join(message_room_id,{"user_id":player_user["user_id"],"participant_id":player_id,
            "character_id":message_char["id"]})
        api.room_approve(message_room_id,{"user_id":dm_user["user_id"],"participant_id":dm_id,
            "player_participant_id":player_id})
        message_started=api.room_start(message_room_id,{"user_id":dm_user["user_id"],"participant_id":dm_id})
        message_session_id=message_started["session"]["session_id"]
        message_payload={"reason":"The players' final exchange irreversibly resolves the conflict.",
            "draft":{"public_summary":"The final exchange closes the case.","dm_hidden_summary":"Human review remains pending."}}
        api.autonomous_dm=AutonomousDM(root,AIRuntime(root,SequenceProvider([decision("conclude_session",message_payload)])))
        concluded_message=api.submit_message({"session_id":message_session_id,"participant_id":player_id,
            "to_participant_id":message_target["participant_id"],"message":"We accept the final outcome."})
        check(concluded_message["ai_round"]["status"]=="completed" and
              api.runtime._get_state(message_session_id)["status"]=="ended",
              "player message did not trigger the same AI conclusion lifecycle")
    print("PASS: autonomous AI DM host, rules, tools, boundaries, diagnostics, and step budget")

if __name__=="__main__": main()
