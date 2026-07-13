let AUTH_CSRF = "";
function trustedRequest(path, options = {}) {
  const url = new URL(path, location.origin);
  const targetParticipantPaths = new Set(["/api/ai/bind", "/api/ai/run", "/api/ai/dm-mode", "/api/ai/providers/test", "/api/characters/bind"]);
  ["user_id", "dm_participant_id", "from_participant_id"].forEach((key) => url.searchParams.delete(key));
  if (!targetParticipantPaths.has(url.pathname)) url.searchParams.delete("participant_id");
  const next = {...options};
  if (typeof next.body === "string" && String(next.headers?.["Content-Type"] || "").includes("application/json")) {
    try {
      const body = JSON.parse(next.body);
      ["user_id", "dm_participant_id", "from_participant_id"].forEach((key) => delete body[key]);
      if (!targetParticipantPaths.has(url.pathname)) delete body.participant_id;
      next.body = JSON.stringify(body);
    } catch (_) {}
  }
  return {path: url.pathname + url.search, options: next};
}

async function api(path, options = {}) {
  const trusted = trustedRequest(path, options);
  path = trusted.path;
  options = trusted.options;
  const method = (options.method || "GET").toUpperCase();
  const headers = {...(options.headers || {})};
  if (!["GET", "HEAD"].includes(method) && AUTH_CSRF) headers["X-CSRF-Token"] = AUTH_CSRF;
  const response = await fetch(path, {...options, headers, credentials: "same-origin"});
  const data = await response.json();
  if (response.status === 401) window.location.replace("/lobby");
  if (!response.ok || data.error) throw new Error(data.message || data.error || "request failed");
  return data;
}

function pretty(value) {
  return JSON.stringify(value || {}, null, 2);
}

function selected(select) {
  return select.options[select.selectedIndex]?.value || "";
}

function isDmParticipant(item) {
  return item?.role_type === "dm" || item?.participant_type === "human_dm" || item?.participant_type === "ai_dm" || item?.permission_level === "dm_hidden";
}

function isPlayerParticipant(item) {
  return item?.role_type === "player" || item?.participant_type === "human_player" || item?.participant_type === "ai_player";
}

function currentParticipantId(kind = "") {
  const selectedId = selected(document.getElementById("participant"));
  if (selectedId) return selectedId;
  const participants = window.TRPG_PARTICIPANTS || [];
  const matcher = kind === "dm" ? isDmParticipant : kind === "player" ? isPlayerParticipant : () => true;
  return participants.find(matcher)?.participant_id || "";
}

let selectedCaseId = "";
let selectedSessionId = "";
let selectedCaseEvents = [];
let currentEventRuntime = null;
// Kept for external clients and legacy smoke coverage; Human DM UI uses /api/actions/review.
const LEGACY_CHECK_ENDPOINTS = ["/api/checks/perform", "/api/checks/request"];

const TEXT = {
  noCases: "\u5f53\u524d\u6ca1\u6709\u6848\u4ef6\u3002\u8bf7\u70b9\u51fb Load Sample \u6216\u521b\u5efa\u65b0\u6848\u4ef6\u3002",
  noSession: "\u5f53\u524d\u6ca1\u6709\u8fd0\u884c\u4e2d\u7684Session\u3002\u8bf7\u521b\u5efa\u6216\u9009\u62e9\u6848\u4ef6\u5e76\u542f\u52a8\u3002",
  noSessionPlayer: "\u5f53\u524d\u6ca1\u6709\u8fd0\u884c\u4e2d\u7684 Session\uff0c\u4f60\u4ecd\u53ef\u4ee5\u521b\u5efa\u6216\u9009\u62e9\u89d2\u8272\u3002",
  noCaseSelected: "\u8bf7\u9009\u62e9\u4e00\u4e2a\u6848\u4ef6\u3002",
};

function humanError(message) {
  const text = String(message || "request failed");
  if (text === "not_found") return "\u8bf7\u6c42\u7684\u8d44\u6e90\u4e0d\u5b58\u5728\uff0c\u6216\u5f53\u524d\u540e\u7aef\u8fd8\u662f\u65e7\u7248\u670d\u52a1\u3002\u8bf7\u91cd\u542f\u670d\u52a1\u540e\u518d\u8bd5\u3002";
  if (text.includes("case not found")) return "\u9009\u4e2d\u7684\u6848\u4ef6\u4e0d\u5b58\u5728\u6216\u5df2\u88ab\u79fb\u9664\uff0c\u8bf7\u91cd\u65b0\u9009\u62e9\u6848\u4ef6\u3002";
  if (text.includes("session not found")) return "\u9009\u4e2d\u7684 Session \u4e0d\u5b58\u5728\u6216\u5df2\u7ed3\u675f\uff0c\u5df2\u5c1d\u8bd5\u5207\u6362\u5230\u53ef\u7528 Session\u3002";
  if (text.includes("only DM participants")) return "\u53ea\u6709 DM \u53ef\u4ee5\u67e5\u770b\u8fd9\u90e8\u5206\u6848\u4ef6\u4fe1\u606f\u3002";
  if (text.includes("participant not found") || text.includes("character") && text.includes("bound")) return "\u5f53\u524d\u89d2\u8272\u5c1a\u672a\u7ed1\u5b9a\u3002";
  if (text.includes("Permission") || text.includes("permission") || text.includes("cannot control")) return "\u6ca1\u6709\u6743\u9650\u6267\u884c\u8be5\u64cd\u4f5c\u3002";
  if (text.includes("provider_not_configured") || text.includes("Provider is not configured")) return "AI Provider \u5c1a\u672a\u914d\u7f6e\u3002";
  if (text.includes("timeout") || text.includes("timed out")) return "\u7f51\u7edc\u8bf7\u6c42\u8d85\u65f6\u3002";
  if (text.includes("invalid_json") || text.includes("invalid_provider_response")) return "\u6a21\u578b\u54cd\u5e94\u683c\u5f0f\u65e0\u6548\u3002";
  return text;
}

function setStatus(id, message) {
  const target = document.getElementById(id);
  if (target) target.textContent = message;
}

function renderReadableRows(rows, emptyText) {
  if (!rows || !rows.length) return `<li class="empty">${escapeHtml(emptyText)}</li>`;
  return rows
    .slice(-18)
    .map((item) => `<li><span>${escapeHtml(item.summary || item)}</span><small>${escapeHtml(item.time || item.type || "")}</small></li>`)
    .join("");
}

async function startApp() {
  initProductUi();
  const isDM = window.TRPG_APP === "dm";
  const url = new URL(window.location.href);
  const entry = await validateLobbyEntry(isDM ? "dm" : "player", url);
  if (!entry) return;
  const participantSelect = document.getElementById("participant");
  const sessionSelect = document.getElementById("session");
  const refreshButton = document.getElementById("refresh");
  const participants = (await api("/api/participants")).participants;
  window.TRPG_PARTICIPANTS = participants;
  let filtered = isDM
    ? participants.filter(isDmParticipant)
    : participants.filter((item) => item.participant_type === "human_player");
  const requestedParticipantId = url.searchParams.get("participant_id");
  if (!isDM && requestedParticipantId) {
    filtered = filtered.filter((item) => item.participant_id === requestedParticipantId);
  }
  participantSelect.innerHTML = filtered.map((item) => `<option value="${item.participant_id}">${item.display_name || item.participant_id}</option>`).join("");
  if (entry.participant_id) participantSelect.value = entry.participant_id;
  const sessions = await refreshSessionOptions(entry.session_id);
  if (!filtered.length) {
    showEmptyState(isDM);
    return;
  }
  refreshButton.addEventListener("click", loadDashboard);
  participantSelect.addEventListener("change", loadDashboard);
  sessionSelect.addEventListener("change", async()=>{await loadDashboard();if(isDM)await loadAiParticipantForm()});

  if (isDM) {
    await loadAiProviders();
    document.getElementById("bindAiProvider")?.addEventListener("click", bindAiProvider);
    document.getElementById("activateAiDm")?.addEventListener("click", activateAiDm);
    document.getElementById("runAiParticipant")?.addEventListener("click", runAiParticipant);
    document.getElementById("testAiProvider")?.addEventListener("click", testAiProvider);
    document.getElementById("aiProvider")?.addEventListener("change", renderSelectedProvider);
    document.getElementById("aiMode")?.addEventListener("change", syncAiMode);
    document.getElementById("useAssistedNarration")?.addEventListener("click", useAssistedNarration);
    document.getElementById("createAiParticipant")?.addEventListener("click", createAiParticipant);
    document.getElementById("newAiType")?.addEventListener("change", syncNewAiType);
    await loadAiParticipantForm();
    initCaseWorkspace();
    document.querySelectorAll("[data-command]").forEach((button) => {
      button.addEventListener("click", async () => {
        if (button.dataset.command === "end" && !confirm("结束该 Session？结束后所有玩家与 AI 角色会解绑，且不能继续游玩。")) return;
        await submitDmRuntimeAction({
          action_type: "session_control",
          command: button.dataset.command,
          content: `Session ${button.dataset.command}`,
        });
        if (button.dataset.command === "end") {
          showToast("Session 已结束，角色绑定已解除。", "success");
          location.href = "/lobby";
          return;
        }
        await loadDashboard();
      });
    });
    prepareHumanDmReviewControls();
    const sendFeedback = document.getElementById("sendFeedback");
    if (sendFeedback) sendFeedback.addEventListener("click", submitFeedback);
    const checkTarget = document.getElementById("checkTarget");
    if (checkTarget) checkTarget.addEventListener("change", syncCheckActorFromTarget);
    const approveAction = document.getElementById("approveAction");
    if (approveAction) approveAction.addEventListener("click", () => submitActionReview("approve"));
    const performCheck = document.getElementById("performCheck");
    if (performCheck) performCheck.addEventListener("click", submitPerformCheck);
    const rejectAction = document.getElementById("rejectAction");
    if (rejectAction) rejectAction.addEventListener("click", () => submitActionReview("reject"));
    document.getElementById("checkActorId")?.addEventListener("change", updateCheckPreview);
    document.getElementById("checkStat")?.addEventListener("change", updateCheckPreview);
    document.getElementById("checkModifier")?.addEventListener("input", updateCheckPreview);
    const rollD100 = document.getElementById("rollD100");
    if (rollD100) rollD100.addEventListener("click", submitRollD100);
    const randomBuff = document.getElementById("randomBuff");
    if (randomBuff) randomBuff.addEventListener("click", () => submitRandomStatus("Buff"));
    const randomDebuff = document.getElementById("randomDebuff");
    if (randomDebuff) randomDebuff.addEventListener("click", () => submitRandomStatus("Debuff"));
    const sessionLuck = document.getElementById("sessionLuck");
    if (sessionLuck) sessionLuck.addEventListener("click", submitSessionLuck);
    const sendNarration = document.getElementById("sendNarration");
    if (sendNarration) sendNarration.addEventListener("click", submitNarration);
    const generateConclusion = document.getElementById("generateConclusion");
    if (generateConclusion) generateConclusion.addEventListener("click", submitConclusionGenerate);
    const viewConclusion = document.getElementById("viewConclusion");
    if (viewConclusion) viewConclusion.addEventListener("click", loadConclusion);
    const approveUpdates = document.getElementById("approveUpdates");
    if (approveUpdates) approveUpdates.addEventListener("click", approveConclusionUpdates);
    const archiveCase = document.getElementById("archiveCase");
    if (archiveCase) archiveCase.addEventListener("click", archiveConclusionCase);
    const createPresetCharacter = document.getElementById("createPresetCharacter");
    if (createPresetCharacter) createPresetCharacter.addEventListener("click", () => submitCharacterCreate(true));
  } else {
    document.getElementById("submit").addEventListener("click", submitAction);
    document.getElementById("requestMove")?.addEventListener("click", submitMoveRequest);
    const sendMessage = document.getElementById("sendMessage");
    if (sendMessage) sendMessage.addEventListener("click", submitPlayerMessage);
    const createCharacter = document.getElementById("createCharacter");
    if (createCharacter) createCharacter.addEventListener("click", () => submitCharacterCreate(false));
    const bindCharacter = document.getElementById("bindCharacter");
    if (bindCharacter) bindCharacter.addEventListener("click", submitCharacterBind);
    initCharacterWizard();
  }
  if (!sessions.length) {
    if (isDM) {
      showEmptyState(true);
      await loadPreplayHiddenInfo();
    }
    else await loadPlayerPreSessionLobby();
  } else {
    await loadDashboard();
  }
}

async function validateLobbyEntry(role, url) {
  let saved = {};
  try { saved = JSON.parse(localStorage.getItem("trpg_lobby") || "{}"); } catch (_) { saved = {}; }
  const participantId = url.searchParams.get("participant_id") || saved.last_participant_id || "";
  const sessionId = url.searchParams.get("session_id") || saved.last_session_id || "";
  if (!participantId || !sessionId) { window.location.replace(`/lobby?role=${role}`); return null; }
  try {
    const auth = await api("/api/auth/me"); AUTH_CSRF = auth.csrf_token;
    await api(`/api/lobby/entry?participant_id=${encodeURIComponent(participantId)}&role=${encodeURIComponent(role)}&session_id=${encodeURIComponent(sessionId)}`);
    delete saved.user_id; localStorage.setItem("trpg_lobby", JSON.stringify({...saved,last_role:role,last_participant_id:participantId,last_session_id:sessionId}));
    return {participant_id:participantId,session_id:sessionId};
  } catch (_) { window.location.replace(`/lobby?role=${role}`); return null; }
}

async function loadAiProviders() {
  const sessionId = selected(document.getElementById("session"));
  let sessionParticipantIds = new Set();
  if (sessionId) { try { const sessionData = await api(`/api/session?session_id=${encodeURIComponent(sessionId)}`); sessionParticipantIds = new Set(sessionData.session?.participants || []); } catch (_) {} }
  const aiParticipants = (window.TRPG_PARTICIPANTS || []).filter((item) => sessionParticipantIds.has(item.participant_id) && item.participant_type === "ai_dm");
  const data = await api("/api/ai/providers");
  const participantSelect = document.getElementById("aiParticipant");
  const providerSelect = document.getElementById("aiProvider");
  if (participantSelect) participantSelect.innerHTML = aiParticipants.map((item) => `<option value="${escapeHtml(item.participant_id)}">${escapeHtml(item.display_name || item.participant_id)} (${escapeHtml(item.participant_type)})</option>`).join("");
  if (providerSelect) providerSelect.innerHTML = (data.providers || []).filter((item) => item.transport_type !== "legacy_alias").map((item) => `<option value="${escapeHtml(item.provider_id)}">${escapeHtml(item.name || item.provider_id)} | ${item.configured === true ? "已配置" : "未配置"}</option>`).join("");
  window.TRPG_AI_PROVIDERS = data.providers || [];
  const newProvider = document.getElementById("newAiProvider");
  if (newProvider) newProvider.innerHTML = (data.providers || []).filter((item) => item.transport_type !== "legacy_alias" && item.configured === true).map((item) => `<option value="${escapeHtml(item.provider_id)}">${escapeHtml(item.name || item.provider_id)}</option>`).join("");
  renderSelectedProvider();
}

async function loadAiParticipantForm() {
  const sessionId=selected(document.getElementById("session"));
  const dmId=new URLSearchParams(location.search).get("participant_id")||currentParticipantId("dm");
  try {
    const lobby=await api(`/api/characters/lobby?participant_id=${encodeURIComponent(dmId)}&session_id=${encodeURIComponent(sessionId)}`);
    const available=(lobby.available_characters||[]).filter(x=>!x.occupied);
    const target=document.getElementById("newAiCharacter");
    if(target)target.innerHTML=available.map(x=>`<option value="${escapeHtml(x.id)}">${escapeHtml(x.name||x.id)}</option>`).join("");
  } catch(error) { setStatus("createAiParticipantStatus",humanError(error.message)); }
  syncNewAiType();
}

function syncNewAiType(){const player=document.getElementById("newAiType")?.value==="ai_player";document.getElementById("newAiCharacterLabel")?.classList.toggle("hidden",!player)}

async function createAiParticipant(){
  const type=document.getElementById("newAiType").value;const name=document.getElementById("newAiName").value.trim();
  const url=new URL(location.href);
  const payload={dm_participant_id:url.searchParams.get("participant_id")||"",session_id:selected(document.getElementById("session")),participant_type:type,display_name:name,provider_profile_id:selected(document.getElementById("newAiProvider")),character_id:type==="ai_player"?selected(document.getElementById("newAiCharacter")):""};
  const button=document.getElementById("createAiParticipant");setBusy(button,true,"创建中…");
  try{const result=await api("/api/ai/participants",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(payload)});document.getElementById("newAiName").value="";window.TRPG_PARTICIPANTS=(await api("/api/participants")).participants;await loadAiProviders();document.getElementById("aiParticipant").value=result.participant.participant_id;await loadAiParticipantForm();await loadDashboard();setStatus("createAiParticipantStatus",`${result.participant.display_name} 已创建并加入当前 Session。`);showToast("AI Participant 已创建","success")}catch(error){const message=humanError(error.message);setStatus("createAiParticipantStatus",message);showToast(message,"error")}finally{setBusy(button,false)}
}

function renderSelectedProvider() {
  const target = document.getElementById("aiProviderDetails");
  if (!target) return;
  const id = selected(document.getElementById("aiProvider"));
  const provider = (window.TRPG_AI_PROVIDERS || []).find((item) => item.provider_id === id) || {};
  target.innerHTML = `<div class="panel-heading"><strong>${escapeHtml(provider.name || provider.provider_id || "未选择")}</strong><span class="badge ${provider.configured ? "running" : "ended"}">${provider.configured ? "已配置" : "未配置"}</span></div><small>${escapeHtml(provider.provider_type || "—")} · ${escapeHtml(provider.transport_type || "—")}</small><p>${escapeHtml(provider.base_url || "未设置 Base URL")}</p><p>Model: ${escapeHtml(provider.model || "未设置")}</p>`;
}

async function bindAiProvider() {
  const status = document.getElementById("aiProviderStatus");
  try {
    await api("/api/ai/bind", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({participant_id: selected(document.getElementById("aiParticipant")), provider_profile_id: selected(document.getElementById("aiProvider")), model_override: document.getElementById("aiModelOverride")?.value.trim() || ""})});
    status.textContent = "Binding saved";
  } catch (error) { status.textContent = `Error: ${humanError(error.message)}`; }
}

async function runAiParticipant() {
  const status = document.getElementById("aiProviderStatus");
  try {
    const assisted = document.getElementById("aiMode")?.value === "assisted";
    const result = await api("/api/ai/run", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({participant_id: selected(document.getElementById("aiParticipant")), session_id: assisted ? "" : selected(document.getElementById("session"))})});
    if (assisted && result.accepted) {
      window.TRPG_ASSISTED_TEXT = result.parsed_response?.text || "";
      const proposal = document.getElementById("assistedProposal");
      if (proposal) proposal.textContent = window.TRPG_ASSISTED_TEXT || "AI 未返回可采用的叙事。";
      document.getElementById("useAssistedNarration")?.classList.toggle("hidden", !window.TRPG_ASSISTED_TEXT);
    }
    const protocolExample = result.participant?.participant_type === "ai_dm" ? '{"response_type":"dm_narration","text":"Short narration","proposals":[]}' : '{"response_type":"player_action","intent":"Inspect the room","action_type":"inspect","visibility":"public"}';
    const rawPreview = String(result.provider_result?.content || "").slice(0, 600);
    status.textContent = result.accepted ? "AI accepted through runtime" : `Rejected: ${result.parsed_response?.error_code || "invalid_output"} · ${result.parsed_response?.message || "runtime rejected output"} · 正确格式：${protocolExample}${rawPreview ? ` · 原始输出：${rawPreview}` : ""}`;
    showToast(result.accepted ? "AI 建议已生成" : "AI 输出被拒绝", result.accepted ? "success" : "error");
    await loadDashboard();
  } catch (error) { status.textContent = `Error: ${humanError(error.message)}`; }
}

async function testAiProvider() {
  const button = document.getElementById("testAiProvider");
  setBusy(button, true, "测试中…");
  try {
    const result = await api("/api/ai/providers/test", {method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({participant_id:currentParticipantId("dm"),provider_profile_id:selected(document.getElementById("aiProvider"))})});
    setStatus("aiProviderStatus", `${result.message} ${result.elapsed_ms}ms`);
    showToast(result.message, result.success ? "success" : "error");
  } catch (error) { const message=humanError(error.message); setStatus("aiProviderStatus",message); showToast(message,"error"); }
  finally { setBusy(button,false); }
}

function syncAiMode() {
  const mode = document.getElementById("aiMode")?.value || "human";
  document.getElementById("activateAiDm")?.classList.toggle("hidden", mode !== "ai");
  document.getElementById("assistedProposal")?.classList.toggle("hidden", mode !== "assisted");
}

async function useAssistedNarration() {
  const text = window.TRPG_ASSISTED_TEXT || "";
  if (!text) return;
  document.getElementById("narrationText").value = text;
  showToast("AI 建议已填入公开叙事，确认后再发布", "success");
}

async function activateAiDm() {
  const status = document.getElementById("aiProviderStatus");
  try {
    await api("/api/ai/dm-mode", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({participant_id: selected(document.getElementById("aiParticipant")), session_id: selected(document.getElementById("session"))})});
    status.textContent = "Active DM mode updated";
  } catch (error) { status.textContent = `Error: ${humanError(error.message)}`; }
}

async function refreshSessionOptions(preferredSessionId = "") {
  const sessionSelect = document.getElementById("session");
  const sessions = (await api("/api/sessions")).sessions.filter((item) => item.runtime?.session_id && ["running", "paused"].includes(String(item.runtime?.status || "").toLowerCase()));
  const preferred = preferredSessionId || selectedSessionId || selected(sessionSelect);
  sessionSelect.innerHTML = sessions
    .map((item) => {
      const sessionId = item.runtime?.session_id || item.id;
      return `<option value="${escapeHtml(sessionId)}">${escapeHtml(item.title || item.id)}</option>`;
    })
    .join("");
  const nextSessionId = sessions.some((item) => (item.runtime?.session_id || item.id) === preferred)
    ? preferred
    : (sessions[0]?.runtime?.session_id || sessions[0]?.id || "");
  if (nextSessionId) sessionSelect.value = nextSessionId;
  selectedSessionId = nextSessionId;
  return sessions;
}

async function loadDashboard() {
  const participantId = selected(document.getElementById("participant"));
  const sessionId = selected(document.getElementById("session"));
  if (!participantId || !sessionId) {
    if (window.TRPG_APP !== "dm" && participantId) {
      await loadPlayerPreSessionLobby();
      return;
    }
    showEmptyState(window.TRPG_APP === "dm");
    if (window.TRPG_APP === "dm" && participantId) await loadPreplayHiddenInfo();
    return;
  }
  let data;
  try {
    const selectedCharacterId=window.TRPG_APP==="player"?new URLSearchParams(location.search).get("character_id")||"":"";
    data = await api(`/api/dashboard?participant_id=${encodeURIComponent(participantId)}&session_id=${encodeURIComponent(sessionId)}&character_id=${encodeURIComponent(selectedCharacterId)}`);
  } catch (error) {
    const readable = humanError(error.message);
    if (String(error.message || "").includes("session not found")) {
      const sessions = await refreshSessionOptions();
      if (sessions.length && selected(document.getElementById("session")) !== sessionId) {
        setStatus("caseStatus", readable);
        return loadDashboard();
      }
      showEmptyState(window.TRPG_APP === "dm");
      setStatus("caseStatus", readable);
      return;
    }
    showError(window.TRPG_APP === "dm", readable);
    return;
  }
  selectedSessionId = sessionId;
  document.getElementById(window.TRPG_APP === "dm" ? "dmEmptyState" : "playerEmptyState")?.classList.add("hidden");
  renderSystemStatus(data.system_status || {});
  renderScene(data.current_scene || {});
  renderSessionHeader(data);
  const history = document.getElementById("history");
  history.innerHTML = renderActionHistory(data);
  history.scrollTop = history.scrollHeight;
  if (window.TRPG_APP === "dm") {
    window.TRPG_SESSION_PARTICIPANTS = data.participants || [];
    renderEventViewerOptions();
    renderDmParticipants(data.participants || [], data.participant_locations || {});
    renderCards(document.getElementById("events"), data.context.visible_state?.active_events || [], "暂无活动事件");
    renderHiddenInfo(data.hidden || {});
    renderDeveloperInfo(data);
    renderActionQueue(data);
    renderFeedbackTargets(data);
    renderCheckTargets(data);
    renderPendingChecks(data.pending_action_reviews || []);
    renderRecentRolls(data.recent_rolls || []);
    renderConclusion(data.conclusion || {});
    renderDmExperiences(data.experiences || {});
    renderDmCharacterLobby(data.character_lobby || {});
    renderAiTriggerStatus((data.ai_dm_autonomy || []).concat(data.ai_trigger_records || []));
    await loadEventRuntime();
  } else {
    renderPlayerCharacter(data);
    renderPlayerCharacterLobby(data.character_lobby || {});
    renderFeedback(data.feedback || []);
    renderPlayerConclusion(data.conclusion || {});
    renderPlayerExperiences(data.experiences || {});
    renderPlayerMessages(data.player_messages || []);
    renderMessageTargets(data.message_targets || []);
    renderPlayerLocations(data);
    renderRecentRolls(data.recent_rolls || []);
  }
}

function renderActionHistory(data) {
  const feed = data.replay_readable || [];
  const count = feed.length;
  setStatus(window.TRPG_APP === "dm" ? "dmFeedCount" : "storyCount", `${count} 条`);
  if (feed.length) return feed.slice(-30).map((item) => timelineRow(item)).join("");
  const readable = data.action_history_readable || [];
  if (readable.length) return renderReadableRows(readable, "No story actions yet.");
  const actions = data.action_history || [];
  if (actions.length) {
    return actions
      .slice(-12)
      .map((item) => {
        const status = item.accepted === false ? `rejected ${item.reason_code || ""}` : item.status;
        const intent = item.intent || "(empty intent)";
        const purpose = item.purpose ? `<br><small>Purpose: ${escapeHtml(item.purpose)}</small>` : "";
        const check = item.requested_check?.stat ? `<br><small>Check: ${escapeHtml(item.requested_check.stat)}</small>` : "";
        return `<li><b>${item.participant_id}</b> -> ${item.actor_id}<br>${escapeHtml(intent)}${purpose}${check}<br><small>${item.action_type || "action"} | ${status}</small></li>`;
      })
      .join("");
  }
  return '<li class="empty">尚无剧情记录，提交第一个行动开始调查。</li>';
}

function timelineRow(item) {
  const raw = typeof item === "string" ? {summary:item} : item || {};
  const type = String(raw.type || raw.entry_type || raw.record_type || "system");
  const text = raw.summary || raw.message || raw.intent || raw.text || "系统记录";
  const css = type.includes("narration") ? "dm-narration" : type.includes("feedback") ? "private-feedback" : type.includes("check") || type.includes("roll") ? "check-result" : type.includes("action") ? "player-action" : "system-message";
  const audit = raw.audit ? `<details><summary>\u5b8c\u6574\u5ba1\u8ba1\u8bb0\u5f55</summary><pre>${escapeHtml(pretty(raw.audit))}</pre></details>` : "";
  return `<li class="${css}"><strong>${escapeHtml(readableType(type))}</strong><div>${escapeHtml(text)}</div><small>${escapeHtml(raw.time || raw.status || "")}</small>${audit}</li>`;
}

function readableType(type) {
  if (type.includes("narration")) return "DM 公开叙事";
  if (type.includes("feedback")) return "私密反馈";
  if (type.includes("check") || type.includes("roll")) return "判定结果";
  if (type.includes("action")) return "玩家行动";
  return "系统提示";
}

function renderActionQueue(data) {
  const target = document.getElementById("actionQueue");
  if (!target) return;
  target.innerHTML = "";
}

function renderFeedback(feedback) {
  const target = document.getElementById("feedback");
  if (!target) return;
  if (!feedback.length) {
    target.innerHTML = '<li class="empty">No DM feedback yet.</li>';
    return;
  }
  target.innerHTML = feedback
    .slice(-12)
    .map((item) => `<li><b>${item.from_participant_id}</b><br>${escapeHtml(item.message)}<br><small>${item.time || ""}</small></li>`)
    .join("");
}

function renderFeedbackTargets(data) {
  const target = document.getElementById("feedbackTarget");
  if (!target) return;
  const targets = data.feedback_targets || [];
  const options = [`<option value="__all__">全体人类玩家</option>`, `<option value="__all_with_ai__">全体玩家（包含 AI）</option>`].concat(
    targets.map((item) => `<option value="${item.participant_id}">${escapeHtml(item.display_name || item.participant_id)}${item.participant_type === "ai_player" ? "（AI）" : ""}</option>`)
  );
  target.innerHTML = options.join("");
}

function renderAiTriggerStatus(rows) {
  const target = document.getElementById("aiTriggerStatus");
  if (!target) return;
  if (!rows.length) { target.innerHTML = '<li class="empty">尚无自动 AI 响应。</li>'; return; }
  target.innerHTML = rows.slice(-20).map((item) => {
    const steps = item.steps || [];
    const last = steps[steps.length - 1] || {};
    const detail = item.message || item.text || item.reason || item.error_code || last.error?.message || last.decision?.type || "已完成";
    const rawPreview = item.raw_preview || last.raw_preview || "";
    const raw = rawPreview ? `<details><summary>模型原始输出预览</summary><pre>${escapeHtml(rawPreview)}</pre></details>` : "";
    return `<li><b>${escapeHtml(item.ai_dm_id || item.participant_id || "AI")}</b> · ${escapeHtml(item.status || "unknown")} · ${steps.length} 步<br>${escapeHtml(detail)}${raw}<small>${escapeHtml(item.updated_at || "")}</small></li>`;
  }).join("");
}

function prepareHumanDmReviewControls() {
  const request = document.getElementById("requestCheck");
  if (request) {
    request.id = "approveAction";
    request.textContent = "\u65e0\u9700\u5224\u5b9a\u901a\u8fc7";
  }
  const perform = document.getElementById("performCheck");
  if (perform) perform.textContent = "\u5224\u5b9a\u5e76\u5904\u7406";
  const actor = document.getElementById("checkActorId");
  if (actor && actor.tagName !== "SELECT") {
    const select = document.createElement("select");
    select.id = "checkActorId";
    actor.replaceWith(select);
  }
  if (!document.getElementById("checkPreview") && document.getElementById("checkStat")) {
    document.getElementById("checkStat").insertAdjacentHTML("afterend", '<div id="checkPreview" class="result-card empty-copy">\u8bf7\u5148\u9009\u62e9\u5f85\u5ba1\u6838\u884c\u52a8\u3002</div>');
  }
  if (!document.getElementById("rejectAction") && perform) {
    perform.insertAdjacentHTML("afterend", '<input id="rejectReason" placeholder="\u9a73\u56de\u539f\u56e0\u6216\u8981\u6c42\u73a9\u5bb6\u91cd\u8ff0\u7684\u5185\u5bb9"><button id="rejectAction" class="danger">\u9a73\u56de / \u8981\u6c42\u91cd\u8ff0</button>');
  }
}

function renderCheckTargets(data) {
  const target = document.getElementById("checkTarget");
  if (!target) return;
  const participants = (data.participants || []).filter((item) => isPlayerParticipant(item));
  target.innerHTML = participants
    .map((item) => `<option value="${escapeHtml(item.participant_id)}" data-actor-id="${escapeHtml((item.controlled_character_ids || [])[0] || "")}">${escapeHtml(item.display_name || item.participant_id)}</option>`)
    .join("");
  syncCheckActorFromTarget();
}

function renderPendingChecks(rows) {
  const target = document.getElementById("pendingChecks");
  if (!target) return;
  if (!rows.length) {
    target.innerHTML = '<li class="empty">\u6682\u65e0\u5f85 DM \u5ba1\u6838\u7684\u73a9\u5bb6\u884c\u52a8\u3002</li>';
    return;
  }
  target.innerHTML = rows
    .slice(-8)
    .map((item) => {
      const check = item.requested_check || {};
      const suggestion = check.stat ? ` · \u73a9\u5bb6\u5efa\u8bae ${escapeHtml(check.stat)}` : "";
      const move = item.action_type === "move_request" ? ` · \u7533\u8bf7\u79fb\u52a8\u5230 ${escapeHtml(item.target_location?.name || "")}` : "";
      return `<li data-queue-id="${escapeHtml(item.queue_id)}"><b>${escapeHtml(item.participant_name || item.participant_id)}</b>${suggestion}${move}<br>${escapeHtml(item.intent || check.reason || "")}<br><small>${escapeHtml(item.queue_id)} | ${escapeHtml(item.created_at || "")} | \u5f85 DM \u5ba1\u6838</small></li>`;
    })
    .join("");
  target.querySelectorAll("[data-queue-id]").forEach((row) => {
    row.addEventListener("click", () => {
      const source = rows.find((item) => item.queue_id === row.dataset.queueId);
      if (!source) return;
      const check = source.requested_check || {};
      const actor = document.getElementById("checkActorId");
      const stat = document.getElementById("checkStat");
      const modifier = document.getElementById("checkModifier");
      const purpose = document.getElementById("checkPurpose");
      const characters = source.characters || [];
      if (actor) {
        actor.innerHTML = characters.map((character) => `<option value="${escapeHtml(character.character_id)}">${escapeHtml(character.name || character.character_id)}</option>`).join("");
        actor.value = source.actor_id || characters[0]?.character_id || "";
      }
      const checkTarget = document.getElementById("checkTarget");
      if (checkTarget) checkTarget.value = source.participant_id || "";
      if (stat) stat.value = check.stat || "OBS";
      if (modifier) modifier.value = String(check.situational_modifier || 0);
      if (purpose) purpose.value = check.reason || source.intent || "";
      window.TRPG_SELECTED_QUEUE_ID = source.queue_id || "";
      window.TRPG_SELECTED_REVIEW = source;
      updateCheckPreview();
    });
  });
}

function updateCheckPreview() {
  const preview = document.getElementById("checkPreview");
  if (!preview) return;
  const source = window.TRPG_SELECTED_REVIEW;
  const actorId = selected(document.getElementById("checkActorId"));
  const stat = selected(document.getElementById("checkStat"));
  const modifier = Number(document.getElementById("checkModifier")?.value || 0);
  const character = source?.characters?.find((item) => item.character_id === actorId);
  if (!source || !character) {
    preview.textContent = "\u8bf7\u5148\u9009\u62e9\u4e00\u9879\u5f85\u5ba1\u6838\u884c\u52a8\u3002";
    return;
  }
  if (stat === "LUCK") {
    preview.textContent = `${character.name || actorId} · LUCK · \u9608\u503c\u4f7f\u7528\u672c\u5c40\u9690\u85cf\u5e78\u8fd0\u503c`;
    return;
  }
  const value = Number(character.stats?.[stat]);
  if (!Number.isFinite(value)) {
    preview.textContent = `${character.name || actorId} \u7f3a\u5c11 ${stat} \u5c5e\u6027\uff0c\u65e0\u6cd5\u5224\u5b9a\u3002`;
    return;
  }
  const threshold = Math.min(95, 30 + value * 10 + modifier);
  preview.textContent = `${character.name || actorId} · ${stat}=${value} · 30 + ${value}×10 + ${modifier} = \u9608\u503c ${threshold}`;
}

function renderRecentRolls(rows) {
  const target = document.getElementById("recentRolls");
  if (!target) return;
  target.innerHTML = rows.length ? rows.slice(-8).map((item) => rollCard(item)).join("") : '<div class="empty-copy">尚无判定记录。</div>';
}

function rollCard(item) {
  const result = item.roll?.result ?? item.result ?? "—";
  const outcome = item.classification?.outcome || item.outcome || "待判定";
  const threshold = item.threshold?.final_threshold ?? item.final_threshold ?? "—";
  const attributeValue = item.threshold?.attribute_value ?? "—";
  const source = item.random_source || item.roll?.random_source || "";
  const time = item.time || item.roll?.time || "";
  return `<article class="result-card"><div class="panel-heading"><strong>${escapeHtml(item.actor_id || item.actor || "角色")}</strong><span class="badge">${escapeHtml(outcomeLabel(outcome))}</span></div><div class="stats-grid"><span class="stat-tile">属性 <strong>${escapeHtml(item.stat || "—")}=${escapeHtml(attributeValue)}</strong></span><span class="stat-tile">修正 <strong>${escapeHtml(item.situational_modifier ?? 0)}</strong></span><span class="stat-tile">阈值 <strong>${escapeHtml(threshold)}</strong></span><span class="stat-tile">D100 <strong>${escapeHtml(result)}</strong></span></div><small>${escapeHtml(item.purpose || item.reason || "")}<br>${escapeHtml(time)}${source ? ` · ${escapeHtml(source)}` : ""}</small></article>`;
}

function outcomeLabel(value) { return ({critical_success:"大成功",success:"成功",failure:"失败",critical_failure:"大失败"})[value] || value || "判定"; }

function renderConclusion(conclusion) {
  const target = document.getElementById("conclusionPanel");
  if (!target) return;
  target.innerHTML = Object.keys(conclusion || {}).length ? `<article class="card"><strong>${escapeHtml(conclusion.title || "结案草稿")}</strong><p>${escapeHtml(conclusion.public_summary || "暂无公开总结")}</p><span class="badge">${escapeHtml(conclusion.final_status || conclusion.status || "draft")}</span></article>` : '<span class="empty-copy">尚无结案草稿。</span>';
}

function renderPlayerConclusion(conclusion) {
  const target = document.getElementById("playerConclusion");
  if (!target) return;
  if (!Object.keys(conclusion || {}).length) {
    target.textContent = "No conclusion yet.";
    return;
  }
  target.innerHTML = `<article class="card"><strong>${escapeHtml(conclusion.title || "结案记录")}</strong><p>${escapeHtml(conclusion.public_summary || "")}</p><small>${escapeHtml(conclusion.archived_at || conclusion.final_status || "")}</small></article>`;
}

function renderPlayerExperiences(data) {
  const target = document.getElementById("playerExperiences");
  if (!target) return;
  const rows = data.experiences || [];
  target.innerHTML = rows.length ? rows.map((item) => {
    const title=item.title||item.name||item.event?.definition?.name||"经历";
    const body=item.what_happened||item.visible_memory||item.summary||item.description||item.note||"";
    const meta=[item.date,item.location].filter(Boolean).join(" · ");
    const details=[item.summary&&item.summary!==body?`<p>${escapeHtml(item.summary)}</p>`:"",item.ending?`<p><strong>结局</strong><br>${escapeHtml(item.ending)}</p>`:""].filter(Boolean).join("");
    return `<article class="timeline-item"><div class="panel-heading"><strong>${escapeHtml(title)}</strong>${item.source==="event_name_match"?'<span class="badge neutral">角色相关案件</span>':""}</div>${meta?`<small>${escapeHtml(meta)}</small>`:""}<p>${escapeHtml(body)}</p>${details?`<details class="collapsible"><summary>查看完整公开记录</summary>${details}</details>`:""}</article>`;
  }).join("") : "暂无角色经历。";
}

function renderDmExperiences(data) {
  const target = document.getElementById("dmExperiences");
  if (!target) return;
  const rows = data.proposals || data.experiences || [];
  renderCards(target, rows, "暂无经历关联或待审批建议。");
}

function renderPlayerCharacterLobby(lobby) {
  const target = document.getElementById("characterLobby");
  const selectTarget = document.getElementById("availableCharacters");
  if (!target || !selectTarget) return;
  const available = lobby.available_characters || [];
  const mine = lobby.my_characters || [];
  target.innerHTML = available.length ? available.map((item) => characterCard(item)).join("") : '<div class="empty-state"><span class="empty-icon">♙</span><p>暂无可选角色，请创建第一名调查员。</p></div>';
  selectTarget.innerHTML = available
    .filter((item) => !item.occupied || item.controlled_by_requester)
    .map((item) => `<option value="${escapeHtml(item.id)}">${escapeHtml(item.name || item.id)}${item.controlled_by_requester ? " (mine)" : ""}</option>`)
    .join("");
}

async function loadPlayerPreSessionLobby() {
  showEmptyState(false);
  try {
    await loadSystemStatus();
  } catch (error) {
    renderSystemStatus({});
  }
  try {
    await loadCharacterLobby();
  } catch (error) {
    setStatus("characterLobbyStatus", `Error: ${humanError(error.message)}`);
  }
}

function renderSystemStatus(status) {
  const target = document.getElementById("systemStatus");
  if (!target) return;
  target.innerHTML = Object.keys(status || {}).length ? `<p>\u5f53\u524d\u6848\u4ef6\uff1a${escapeHtml(status.current_case?.title || "\u672a\u9009\u62e9")}</p><p>\u8fd0\u884c\u72b6\u6001\uff1a${escapeHtml(diagnosticStatus(status.runtime_status || "\u672a\u542f\u52a8"))}</p>` : "\u6682\u65e0\u7cfb\u7edf\u72b6\u6001\u3002";
}

function diagnosticStatus(value) {
  const labels = {
    running: "\u8fd0\u884c\u4e2d", paused: "\u5df2\u6682\u505c", ended: "\u5df2\u7ed3\u675f", draft: "\u51c6\u5907\u4e2d",
    human: "\u4eba\u7c7b DM", ai: "AI DM", human_dm: "\u4eba\u7c7b DM", ai_dm: "AI DM",
    human_player: "\u4eba\u7c7b\u73a9\u5bb6", ai_player: "AI \u73a9\u5bb6", observer: "\u89c2\u5bdf\u8005",
    public: "\u516c\u5f00", player: "\u73a9\u5bb6\u53ef\u89c1", dm_hidden: "\u4ec5 DM \u53ef\u89c1",
  };
  const key = String(value ?? "").toLowerCase();
  return labels[key] || String(value || "\u672a\u8bbe\u7f6e");
}

function diagnosticRows(rows) {
  if (!rows.length) return '<p class="empty-copy">\u6682\u65e0\u6570\u636e\u3002</p>';
  return rows.map(([label, value]) => `<div class="diagnostic-row"><span>${escapeHtml(label)}</span><strong>${escapeHtml(value)}</strong></div>`).join("");
}

function diagnosticRecordType(value) {
  const type = String(value || "").toLowerCase();
  if (type.includes("narration")) return "DM \u53d9\u4e8b";
  if (type.includes("location")) return "\u5730\u70b9\u53d8\u66f4";
  if (type.includes("feedback")) return "\u79c1\u5bc6\u53cd\u9988";
  if (type.includes("check") || type.includes("roll")) return "\u5224\u5b9a\u8bb0\u5f55";
  if (type.includes("action")) return "\u73a9\u5bb6\u884c\u52a8";
  if (type.includes("event")) return "\u4e8b\u4ef6\u8bb0\u5f55";
  if (type.includes("session") || type.includes("turn") || type.includes("round")) return "\u573a\u6b21\u8fd0\u884c";
  if (type.includes("random") || type.includes("luck")) return "\u968f\u673a\u7ed3\u679c";
  if (type.includes("ai")) return "AI \u8c03\u5ea6";
  return "\u5176\u4ed6\u7cfb\u7edf\u8bb0\u5f55";
}

function renderDeveloperInfo(data) {
  if (window.TRPG_APP !== "dm") return;
  const session = data.session || {};
  const status = data.system_status || {};
  const participants = data.participants || [];
  const locations = data.participant_locations || {};
  const replayRecords = data.replay?.records || [];
  const recentTypes = [...new Set(replayRecords.slice(-12).map((item) => item.type || item.entry_type).filter(Boolean))];
  const runtime = document.getElementById("developerRuntime");
  if (runtime) runtime.innerHTML = diagnosticRows([
    ["\u5f53\u524d\u6848\u4ef6", status.current_case?.title || "\u672a\u9009\u62e9"],
    ["\u5f53\u524d\u573a\u6b21", session.title || session.session_id || "\u672a\u9009\u62e9"],
    ["\u8fd0\u884c\u72b6\u6001", diagnosticStatus(session.status || status.runtime_status)],
    ["\u5f53\u524d\u56de\u5408", `${session.current_round || 1} / ${session.current_turn || "\u65e0"}`],
    ["\u4e3b\u6301\u6a21\u5f0f", diagnosticStatus(session.dm_mode || "human")],
    ["\u6d3b\u52a8 DM", session.active_dm_id || "\u672a\u6307\u5b9a"],
    ["\u5f85\u5904\u7406\u961f\u5217", String(session.queued_actions ?? (data.pending_action_reviews || []).length)],
  ]);
  const participantTarget = document.getElementById("developerParticipants");
  if (participantTarget) participantTarget.innerHTML = participants.length ? participants.map((item) => {
    const location = locations[item.participant_id] || {};
    const characters = (item.controlled_character_ids || []).join("\u3001") || "\u672a\u7ed1\u5b9a";
    return `<article class="diagnostic-card"><strong>${escapeHtml(item.display_name || item.participant_id)}</strong><span>${escapeHtml(diagnosticStatus(item.participant_type))}</span><small>\u6743\u9650\uff1a${escapeHtml(diagnosticStatus(item.permission_level))}</small><small>\u89d2\u8272\uff1a${escapeHtml(characters)}</small><small>\u5730\u70b9\uff1a${escapeHtml(location.name || "\u672a\u6307\u5b9a")}</small></article>`;
  }).join("") : '<p class="empty-copy">\u5f53\u524d Session \u6ca1\u6709\u53c2\u4e0e\u8005\u3002</p>';
  const records = document.getElementById("developerRecords");
  if (records) records.innerHTML = diagnosticRows([
    ["\u56de\u653e\u8bb0\u5f55", `${replayRecords.length} \u6761`],
    ["\u6700\u8fd1\u8bb0\u5f55\u7c7b\u578b", recentTypes.length ? [...new Set(recentTypes.map(diagnosticRecordType))].join("\u3001") : "\u6682\u65e0"],
    ["\u5f85 DM \u5ba1\u6838", `${(data.pending_action_reviews || []).length} \u9879`],
    ["\u5f85\u5904\u7406\u5224\u5b9a", `${(data.pending_checks || []).length} \u9879`],
    ["AI \u8c03\u5ea6\u8bb0\u5f55", `${(data.ai_trigger_records || []).length} \u6761`],
    ["AI DM \u81ea\u4e3b\u8bb0\u5f55", `${(data.ai_dm_autonomy || []).length} \u6761`],
  ]);
  const rawReplay = document.getElementById("rawReplay");
  if (rawReplay) rawReplay.textContent = pretty(data.replay || {});
  const dashboardRaw = document.getElementById("developerDashboardRaw");
  if (dashboardRaw) dashboardRaw.textContent = pretty({session: data.session || {}, system_status: data.system_status || {}, participant_locations: locations, pending_action_reviews: data.pending_action_reviews || [], pending_checks: data.pending_checks || []});
  const hiddenRaw = document.getElementById("hiddenRaw");
  if (hiddenRaw) hiddenRaw.textContent = pretty(data.hidden || {});
}

async function loadSystemStatus() {
  const participantId = currentParticipantId(window.TRPG_APP === "dm" ? "dm" : "player");
  const sessionId = selected(document.getElementById("session"));
  const status = await api(`/api/system/status?participant_id=${encodeURIComponent(participantId)}&session_id=${encodeURIComponent(sessionId)}`);
  renderSystemStatus(status);
  return status;
}

function renderDmCharacterLobby(lobby) {
  const target = document.getElementById("dmCharacterAssignments");
  if (!target) return;
  const characters = lobby.available_characters || [];
  target.innerHTML = characters.length ? characters.map((item) => characterCard(item)).join("") : '<span class="empty-copy">暂无角色。</span>';
}

function parseStatsInput(value) {
  const stats = {};
  String(value || "").split(",").forEach((part) => {
    const [key, raw] = part.split("=");
    if (!key || raw === undefined) return;
    stats[key.trim()] = Number(raw.trim());
  });
  return stats;
}

function characterPayload(prefix, preset) {
  return {
    participant_id: currentParticipantId(preset ? "dm" : "player"),
    created_by: currentParticipantId(preset ? "dm" : "player"),
    preset,
    name: document.getElementById(`${prefix}Name`)?.value.trim() || "",
    gender: document.getElementById(`${prefix}Gender`)?.value.trim() || "",
    age: Number(document.getElementById(`${prefix}Age`)?.value || 0),
    identity: document.getElementById(`${prefix}Identity`)?.value.trim() || "",
    appearance: document.getElementById(`${prefix}Appearance`)?.value.trim() || "",
    family_background: document.getElementById(`${prefix}Family`)?.value.trim() || "",
    talent_ability: {description: document.getElementById(`${prefix}TalentAbility`)?.value.trim() || ""},
    stats: parseStatsInput(document.getElementById(`${prefix}Stats`)?.value || ""),
  };
}

async function submitCharacterCreate(preset) {
  const statusId = preset ? "dmCharacterStatus" : "characterLobbyStatus";
  const prefix = preset ? "dmChar" : "newChar";
  setStatus(statusId, "Creating...");
  try {
    const result = await api("/api/characters/create", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(characterPayload(prefix, preset)),
    });
    setStatus(statusId, `Created ${result.character_id}`);
    showToast("角色已创建", "success");
    if (!preset) document.getElementById("characterModal")?.classList.remove("open");
    if (!preset && !selected(document.getElementById("session"))) await loadPlayerPreSessionLobby();
    else await loadDashboard();
  } catch (error) {
    setStatus(statusId, `Error: ${humanError(error.message)}`);
    showToast(humanError(error.message), "error");
  }
}

async function loadCharacterLobby() {
  const participantId = currentParticipantId(window.TRPG_APP === "dm" ? "dm" : "player");
  const sessionId = selected(document.getElementById("session"));
  const lobby = await api(`/api/characters/lobby?participant_id=${encodeURIComponent(participantId)}&session_id=${encodeURIComponent(sessionId)}`);
  if (window.TRPG_APP === "dm") renderDmCharacterLobby(lobby);
  else renderPlayerCharacterLobby(lobby);
  return lobby;
}

async function submitCharacterBind() {
  const characterId = selected(document.getElementById("availableCharacters"));
  if (!characterId) {
    setStatus("characterLobbyStatus", "Choose a character.");
    return;
  }
  try {
    await api("/api/characters/bind", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({
        session_id: selected(document.getElementById("session")),
        participant_id: currentParticipantId("player"),
        character_id: characterId,
      }),
    });
    setStatus("characterLobbyStatus", "Bound");
    const nextUrl=new URL(location.href);nextUrl.searchParams.set("character_id",characterId);history.replaceState({},"",nextUrl);
    await loadCharacterLobby();
    if (!selected(document.getElementById("session"))) await loadPlayerPreSessionLobby();
    else await loadDashboard();
  } catch (error) {
    setStatus("characterLobbyStatus", `Error: ${humanError(error.message)}`);
  }
}

async function loadConclusion() {
  const status = document.getElementById("conclusionStatus");
  try {
    const result = await api(`/api/conclusion-show?session_id=${encodeURIComponent(selected(document.getElementById("session")))}&participant_id=${encodeURIComponent(currentParticipantId("dm"))}`);
    renderConclusion(result.conclusion || {});
    if (status) status.textContent = "Loaded";
  } catch (error) {
    if (status) status.textContent = `Error: ${humanError(error.message)}`;
  }
}

async function submitConclusionGenerate() {
  const status = document.getElementById("conclusionStatus");
  try {
    const result = await api("/api/conclusion-generate", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({
        session_id: selected(document.getElementById("session")),
        participant_id: currentParticipantId("dm"),
        draft: {
          public_summary: "pending",
          dm_hidden_summary: "pending",
        },
      }),
    });
    renderConclusion(result.conclusion || {});
    if (status) status.textContent = "Draft generated";
    await loadDashboard();
  } catch (error) {
    if (status) status.textContent = `Error: ${humanError(error.message)}`;
  }
}

async function approveConclusionUpdates() {
  const status = document.getElementById("conclusionStatus");
  try {
    const shown = await api(`/api/conclusion-show?session_id=${encodeURIComponent(selected(document.getElementById("session")))}&participant_id=${encodeURIComponent(currentParticipantId("dm"))}`);
    const conclusion = shown.conclusion || {};
    const basePayload = {
      session_id: selected(document.getElementById("session")),
      participant_id: currentParticipantId("dm"),
    };
    const approvals = [];
    for (const proposal of conclusion.character_update_proposals || []) {
      if (proposal.status === "pending_dm_approval") approvals.push(api("/api/conclusion-approve-character-update", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({...basePayload, proposal_id: proposal.proposal_id})}));
    }
    for (const proposal of conclusion.npc_update_proposals || []) {
      if (proposal.status === "pending_dm_approval") approvals.push(api("/api/conclusion-approve-npc-update", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({...basePayload, proposal_id: proposal.proposal_id})}));
    }
    for (const proposal of conclusion.world_update_proposals || []) {
      if (proposal.status === "pending_dm_approval") approvals.push(api("/api/conclusion-approve-world-update", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({...basePayload, proposal_id: proposal.proposal_id})}));
    }
    await Promise.all(approvals);
    if (status) status.textContent = approvals.length ? "Updates approved" : "No pending updates";
    await loadConclusion();
  } catch (error) {
    if (status) status.textContent = `Error: ${humanError(error.message)}`;
  }
}

async function archiveConclusionCase() {
  const status = document.getElementById("conclusionStatus");
  try {
    const result = await api("/api/conclusion-archive-case", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({
        session_id: selected(document.getElementById("session")),
        participant_id: currentParticipantId("dm"),
      }),
    });
    if (status) status.textContent = "Case archived";
    renderConclusion(result);
    await loadCases({showLoading: false, finalStatus: "Success"});
  } catch (error) {
    if (status) status.textContent = `Error: ${humanError(error.message)}`;
  }
}

function renderPlayerMessages(messages) {
  const target = document.getElementById("messages");
  if (!target) return;
  if (!messages.length) {
    target.innerHTML = '<li class="empty">No player messages yet.</li>';
    return;
  }
  target.innerHTML = messages
    .slice(-12)
    .map((item) => `<li><b>${item.from_participant_id}</b> -> ${item.to_participant_id}<br>${escapeHtml(item.message)}<br><small>${item.time || ""}</small></li>`)
    .join("");
}

function renderMessageTargets(targets) {
  const target = document.getElementById("messageTarget");
  if (!target) return;
  target.innerHTML = targets
    .map((item) => `<option value="${item.participant_id}">${escapeHtml(item.display_name || item.participant_id)}</option>`)
    .join("");
}

function renderHiddenInfo(hidden) {
  const sections = {
    hiddenWorld: {
      world: hidden.world || hidden.world_state || hidden.worlds || [],
      scene: hidden.current_scene || hidden.scene || hidden.scenario || {},
      visibility_context: hidden.visibility_context || {},
    },
    hiddenNpcs: {
      archive_npcs: hidden.npcs || hidden.npc || [],
      case_npcs: hidden.case_npcs || [],
    },
    hiddenEvents: {
      case_events: hidden.case_events || [],
      event_definitions: hidden.event_definitions || hidden.definitions || [],
      active_events: hidden.active_events || [],
      event_states: hidden.event_states || hidden.events || [],
      event_effects: hidden.event_effects || [],
    },
    hiddenSessions: hidden.sessions || hidden.session || [],
    hiddenRaw: hidden,
  };
  Object.entries(sections).forEach(([id, value]) => {
    const target = document.getElementById(id);
    if (target) target.textContent = pretty(value);
  });
}

function setHiddenInfoText(message) {
  ["hiddenWorld", "hiddenNpcs", "hiddenEvents", "hiddenSessions", "hiddenRaw"].forEach((id) => {
    const target = document.getElementById(id);
    if (target) target.textContent = message;
  });
}

function initProductUi() {
  document.querySelectorAll(".tab").forEach((button) => button.addEventListener("click", () => {
    document.querySelectorAll(".tab").forEach((item) => item.classList.toggle("active", item === button));
    document.querySelectorAll(".tab-panel").forEach((panel) => panel.classList.toggle("active", panel.dataset.panel === button.dataset.tab));
  }));
  syncAiMode();
  const dmModal = document.getElementById("dmCharacterModal");
  document.getElementById("openDmCharacterModal")?.addEventListener("click", () => dmModal?.classList.add("open"));
  document.querySelectorAll("[data-close-dm-modal]").forEach((item) => item.addEventListener("click", () => dmModal?.classList.remove("open")));
}

function showToast(message, type = "success") {
  const region = document.getElementById("toastRegion");
  if (!region) return;
  const item = document.createElement("div"); item.className = `toast ${type}`; item.textContent = message; region.appendChild(item);
  setTimeout(() => item.remove(), 3600);
}

function setBusy(button, busy, label = "处理中…") {
  if (!button) return;
  if (busy) { button.dataset.label = button.textContent; button.textContent = label; button.disabled = true; }
  else { button.textContent = button.dataset.label || button.textContent; button.disabled = false; }
}

function renderCards(target, rows, emptyText) {
  if (!target) return;
  target.innerHTML = rows.length ? rows.map((item) => `<article class="card"><strong>${escapeHtml(item.name || item.title || item.id || "记录")}</strong><p>${escapeHtml(item.summary || item.description || item.status || "")}</p></article>`).join("") : `<span class="empty-copy">${escapeHtml(emptyText)}</span>`;
}

function characterCard(item) {
  const tags = item.tags || item.current?.tags || [];
  return `<article class="character-card ${item.controlled_by_requester ? "selected" : ""}"><div class="panel-heading"><strong>${escapeHtml(item.name || item.id || "未命名")}</strong><span class="badge ${item.occupied ? "paused" : "running"}">${item.occupied ? "已绑定" : "可选择"}</span></div><p>${escapeHtml(item.identity || item.current?.identity || "身份未填写")}</p><small>SAN ${escapeHtml(item.SAN ?? item.san ?? item.current?.SAN ?? "—")} · ${escapeHtml((tags || []).join(" / ") || "无标签")}</small><p>${escapeHtml(item.session_id ? `Session ${item.session_id}` : "未加入 Session")}</p></article>`;
}

function renderScene(scene) {
  const target = document.getElementById("scene"); if (!target) return;
  target.innerHTML = Object.keys(scene || {}).length ? `<strong>${escapeHtml(scene.name || scene.title || scene.scene_id || "当前场景")}</strong><p>${escapeHtml(scene.description || scene.public_description || scene.summary || "暂无场景描述")}</p>` : '<span class="empty-copy">尚未进入场景。</span>';
}

function renderSessionHeader(data) {
  const session = data.session || {}; const status = String(session.status || "draft").toLowerCase();
  const aiHosted = session.dm_mode === "ai" && session.active_dm_id;
  const badge = document.getElementById("sessionBadge"); if (badge) { badge.textContent = status.toUpperCase(); badge.className = `badge ${status}`; }
  document.querySelectorAll("[data-command]").forEach((button) => {
    const command = button.dataset.command;
    button.disabled = (command === "start" && status === "running") || (command === "pause" && status !== "running") || (command === "next_turn" && (status !== "running" || aiHosted)) || (command === "end" && ["ended","draft"].includes(status));
  });
  document.querySelectorAll(".tab-panel button, #sendNarration, #sendFeedback").forEach((button) => { button.disabled = Boolean(aiHosted); });
  const host = document.getElementById("aiHostStatus");
  if (host) host.textContent = aiHosted ? `AI DM ${session.active_dm_id} 正在全自主主持。每次玩家行动最多执行 3 个内部步骤。` : "当前 Session 尚未由 AI DM 接管；请回 Lobby 指定本局 AI DM。";
  const caseTitle = document.getElementById("currentCaseTitle"); if (caseTitle) caseTitle.textContent = data.system_status?.current_case?.title || "尚未选择案件";
}

function renderDmParticipants(rows, locations = {}) {
  const target = document.getElementById("players"); if (!target) return;
  target.innerHTML = rows.length ? rows.map((item) => { const location=locations[item.participant_id]||{}; return `<article class="card"><strong>${escapeHtml(item.display_name || item.participant_id)}</strong><p>${escapeHtml(item.participant_type || "参与者")}</p><small>地点：${escapeHtml(location.name || "未指定")}</small></article>`; }).join("") : '<span class="empty-copy">暂无参与者。</span>';
}

function renderPlayerLocations(data) {
  const location = data.participant_location || {};
  setStatus("currentPlayerLocation", location.name || "未指定地点");
  setStatus("statusLocation", location.name || "未指定地点");
  const target = document.getElementById("moveTarget");
  if (!target) return;
  target.innerHTML = (data.available_locations || []).map((item) => `<option value="${escapeHtml(item.location_id)}">${escapeHtml(item.name)}</option>`).join("");
  target.disabled = !target.options.length;
  const button = document.getElementById("requestMove"); if (button) button.disabled = !target.options.length;
}

function renderPlayerCharacter(data) {
  const characters = data.context?.visible_state?.characters || [];
  const character = characters[0] || {}; const current = character.current || character; const base = character.base || character;
  const stats = current.stats || base.stats || current.attributes || {};
  const talentAbility = character.talent_ability || {description:"",linked_stat:"TALENT"};
  const name = current.name || base.name || character.name || "尚未绑定";
  setStatus("statusCharacterName", name); setStatus("statusIdentity", current.identity || base.identity || "身份未填写");
  const san = Number(current.SAN ?? current.san ?? base.SAN ?? 0); setStatus("sanValue", Number.isFinite(san) ? san : "—");
  const bar = document.getElementById("sanBar"); if (bar) bar.style.width = `${Math.max(0,Math.min(100,san))}%`;
  setStatus("statusLocation", data.current_scene?.name || data.current_scene?.title || "未知"); setStatus("statusTurn", data.session?.current_turn || "—");
  const sessionBadge = document.getElementById("statusSession"); if (sessionBadge) { const s=data.session?.status || "draft"; sessionBadge.textContent=s; sessionBadge.className=`badge ${s}`; }
  const target=document.getElementById("character"); if(target) target.innerHTML=character.name||base.name ? `<strong>${escapeHtml(name)}</strong><p>${escapeHtml(current.identity || base.identity || "")}</p><small>${escapeHtml(current.appearance || base.appearance || "")}</small>${talentAbility.description?`<p><b>独特天赋：</b>${escapeHtml(talentAbility.description)}</p>`:""}` : '<span class="empty-copy">当前角色尚未绑定。</span>';
  const talentToggle=document.getElementById("useTalentAbility"); if(talentToggle){talentToggle.disabled=!talentAbility.description;talentToggle.title=talentAbility.description||"当前角色未填写独特天赋";if(talentToggle.disabled)talentToggle.checked=false;}
  const statsTarget=document.getElementById("characterStats"); if(statsTarget) statsTarget.innerHTML=Object.entries(stats).map(([key,value])=>`<span class="stat-tile">${escapeHtml(key)}<strong>${escapeHtml(value)}</strong></span>`).join("") || '<span class="empty-copy">暂无属性。</span>';
  const tags=current.tags||base.tags||[]; const tagTarget=document.getElementById("characterTags"); if(tagTarget) tagTarget.innerHTML=tags.map((tag)=>`<span class="badge">${escapeHtml(tag)}</span>`).join("") || '<span class="empty-copy">无标签</span>';
  const statuses=current.statuses||current.buffs||[]; renderCards(document.getElementById("characterStatuses"),Array.isArray(statuses)?statuses:[],"无 Buff / Debuff");
  renderCards(document.getElementById("knownClues"),data.current_scene?.known_clues||data.current_scene?.clues||[],"暂无已知线索");
}

function initCharacterWizard() {
  const modal=document.getElementById("characterModal"); if(!modal)return;
  const stats=["STR","DEX","OBS","IDEA","WILL","SOC","TALENT"];
  document.getElementById("statAllocator").innerHTML=stats.map((key)=>`<label class="stat-control">${key}<input type="number" min="0" max="7" value="${key === "SOC" || key === "TALENT" ? 3 : 2}" data-stat="${key}"></label>`).join("");
  document.querySelectorAll("[data-close-modal]").forEach((x)=>x.addEventListener("click",()=>modal.classList.remove("open")));
  document.getElementById("openCharacterWizard")?.addEventListener("click",()=>{window.TRPG_WIZARD_STEP=1;modal.classList.add("open");updateWizard();});
  document.getElementById("wizardNext")?.addEventListener("click",()=>{window.TRPG_WIZARD_STEP=Math.min(3,(window.TRPG_WIZARD_STEP||1)+1);updateWizard();});
  document.getElementById("wizardBack")?.addEventListener("click",()=>{window.TRPG_WIZARD_STEP=Math.max(1,(window.TRPG_WIZARD_STEP||1)-1);updateWizard();});
  document.querySelectorAll("[data-stat]").forEach((x)=>x.addEventListener("input",updateBudget)); updateBudget();
}

function updateBudget() {
  const inputs=[...document.querySelectorAll("[data-stat]")]; const used=inputs.reduce((sum,x)=>sum+Number(x.value||0),0);
  setStatus("pointBudget",`已用 ${used} / 剩余 ${16-used}`); const serialized=inputs.map((x)=>`${x.dataset.stat}=${x.value}`).join(","); const target=document.getElementById("newCharStats"); if(target)target.value=serialized;
  document.getElementById("wizardNext")?.toggleAttribute("disabled",(window.TRPG_WIZARD_STEP||1)===2 && used!==16);
}

function updateWizard() {
  const step=window.TRPG_WIZARD_STEP||1; document.querySelectorAll(".wizard-step").forEach((x)=>x.classList.toggle("hidden",Number(x.dataset.step)!==step));
  document.querySelectorAll(".stepper span").forEach((x,i)=>x.classList.toggle("active",i<step)); document.getElementById("wizardBack").disabled=step===1;
  document.getElementById("wizardNext").classList.toggle("hidden",step===3); document.getElementById("createCharacter").classList.toggle("hidden",step!==3);
  if(step===3) document.getElementById("characterConfirm").innerHTML=`<strong>${escapeHtml(document.getElementById("newCharName").value||"未命名")}</strong><p>${escapeHtml(document.getElementById("newCharIdentity").value||"身份未填写")}</p><p>${escapeHtml(document.getElementById("newCharStats").value)}</p><p>${escapeHtml(document.getElementById("newCharTalentAbility").value||"未填写独特天赋")}</p>`; updateBudget();
}

async function loadPreplayHiddenInfo() {
  const participantId = currentParticipantId("dm");
  if (!participantId) return;
  try {
    const data = await api(`/api/preplay/hidden?participant_id=${encodeURIComponent(participantId)}`);
    renderHiddenInfo(data);
  } catch (error) {
    setHiddenInfoText(`\u52a0\u8f7d\u5931\u8d25\uff1a${humanError(error.message)}`);
  }
}

function initCaseWorkspace() {
  const bindings = {
    refreshCases: loadCases,
    loadSampleCase: importSampleCase,
    createCase: createCase,
    addLocation: addLocation,
    addClue: addClue,
    addHidden: addHidden,
    addEvent: addEvent,
    startCaseSession: startCaseSession,
  };
  Object.entries(bindings).forEach(([id, handler]) => {
    const target = document.getElementById(id);
    if (target && !target.getAttribute("onclick")) target.addEventListener("click", handler);
  });
  document.getElementById("eventVisibility")?.addEventListener("change", () => renderEventViewerOptions());
  loadCases();
}

async function loadCases(options = {}) {
  const {showLoading = true, loadDetail = true, finalStatus = null} = options;
  if (showLoading) setStatus("caseStatus", "Loading...");
  try {
    const result = await api("/api/cases");
    const cases = result.cases || [];
    renderCaseList(cases);
    if (loadDetail && selectedCaseId) {
      await loadSelectedCase({showLoading: false, finalStatus: ""});
    }
    if (finalStatus !== "") {
      setStatus("caseStatus", finalStatus || (cases.length ? "Success" : TEXT.noCases));
    }
  } catch (error) {
    setStatus("caseStatus", `Failed: ${humanError(error.message)}`);
  }
}

function renderCaseList(cases) {
  const target = document.getElementById("caseList");
  if (!target) return;
  if (!cases.length) {
    selectedCaseId = "";
    target.innerHTML = `<li class="empty">${TEXT.noCases}</li>`;
    renderSelectedCase(null, null, []);
    return;
  }
  if (!selectedCaseId || !cases.some((item) => item.case_id === selectedCaseId)) {
    selectedCaseId = cases[0].case_id;
  }
  target.innerHTML = cases
    .map((item) => {
      const active = item.case_id === selectedCaseId ? " active" : "";
      return `<li class="case-row card${active}" data-case-id="${escapeHtml(item.case_id)}"><div class="panel-heading"><b>${escapeHtml(item.title || item.case_id)}</b><span class="badge ${escapeHtml(item.status || "neutral")}">${escapeHtml(item.status || "draft")}</span></div><p>${escapeHtml(item.source || "现场案件")}</p><small>${(item.locations || []).length} 地点 · ${(item.events || []).length} 事件</small></li>`;
    })
    .join("");
  target.querySelectorAll("[data-case-id]").forEach((row) => {
    row.addEventListener("click", async () => {
      selectedCaseId = row.dataset.caseId || "";
      renderCaseList(cases);
      await loadSelectedCase();
    });
  });
}

async function loadSelectedCase(options = {}) {
  const {showLoading = true, finalStatus = "Success"} = options;
  if (!selectedCaseId) return;
  const participantId = currentParticipantId("dm");
  if (!participantId) {
    setStatus("caseStatus", "Failed: No DM participant is available.");
    return;
  }
  if (showLoading) setStatus("caseStatus", "Loading...");
  try {
    const publicView = await api(`/api/cases/${encodeURIComponent(selectedCaseId)}?role=player`);
    const dmView = await api(`/api/cases/${encodeURIComponent(selectedCaseId)}?participant_id=${encodeURIComponent(participantId)}`);
    const proposals = await api(`/api/cases/${encodeURIComponent(selectedCaseId)}/proposals?participant_id=${encodeURIComponent(participantId)}`);
    renderSelectedCase(publicView.case, dmView.case, proposals.proposals || []);
    if (finalStatus) setStatus("caseStatus", finalStatus);
  } catch (error) {
    selectedCaseId = "";
    renderSelectedCase(null, null, []);
    setStatus("caseStatus", `Failed: ${humanError(error.message)}`);
  }
}

function renderSelectedCase(publicCase, dmCase, proposals) {
  const hiddenTarget = document.getElementById("caseHidden");
  const proposalsTarget = document.getElementById("caseProposals");
  if (hiddenTarget) hiddenTarget.innerHTML = dmCase ? `<article class="card"><strong>隐藏资料</strong><p>${escapeHtml((dmCase.hidden_information || dmCase.hidden || []).map ? (dmCase.hidden_information || dmCase.hidden || []).join("；") : String(dmCase.hidden_information || dmCase.hidden || "暂无隐藏资料"))}</p></article>` : TEXT.noCaseSelected;
  renderCards(proposalsTarget, proposals || [], "暂无 AI 建议。");
  selectedCaseEvents = dmCase?.events || [];
  renderCaseEvents();
  const summary = document.getElementById("caseSummary"); if (summary && publicCase) summary.innerHTML = `<span class="badge ${publicCase.status || "neutral"}">${escapeHtml(publicCase.status || "draft")}</span><p>${escapeHtml(publicCase.public_intro || "")}</p><small>${(publicCase.locations || []).length} 地点 · ${(publicCase.events || []).length} 事件</small>`;
}

function currentRoomPlayers() {
  const memberIds = new Set((window.TRPG_SESSION_PARTICIPANTS || []).map((item) => String(item.participant_id || "")));
  return (window.TRPG_PARTICIPANTS || []).filter((item) => memberIds.has(String(item.participant_id || "")) && isPlayerParticipant(item));
}

function viewerNames(viewers) {
  const byId = new Map((window.TRPG_PARTICIPANTS || []).map((item) => [String(item.participant_id || ""), item.display_name || item.participant_id]));
  return (viewers || []).map((id) => byId.get(String(id)) || String(id));
}

function renderEventViewerOptions(selectedIds = null) {
  const visibility = selected(document.getElementById("eventVisibility"));
  const field = document.getElementById("eventViewerField");
  const target = document.getElementById("eventViewers");
  if (!field || !target) return;
  field.classList.toggle("hidden", visibility !== "player");
  if (visibility !== "player") return;
  const selectedSet = new Set(selectedIds || Array.from(target.querySelectorAll("input:checked")).map((item) => item.value));
  const players = currentRoomPlayers();
  target.innerHTML = players.length ? players.map((item) => `<label><input type="checkbox" value="${escapeHtml(item.participant_id)}"${selectedSet.has(String(item.participant_id)) ? " checked" : ""}>${escapeHtml(item.display_name || item.participant_id)}${item.participant_type === "ai_player" ? "（AI）" : ""}</label>`).join("") : '<p class="empty-copy">当前房间还没有玩家成员。</p>';
}

function eventStatusLabel(status) {
  return status === "active" ? "进行中" : status === "resolved" ? "已结束" : "尚未开始";
}

function renderCaseEvents() {
  const target = document.getElementById("caseEvents");
  const count = document.getElementById("caseEventCount");
  if (!target) return;
  if (count) count.textContent = `${selectedCaseEvents.length} 个`;
  if (!selectedCaseId) {
    target.innerHTML = '<p class="empty-copy">请先选择案件。</p>';
    return;
  }
  if (!selectedCaseEvents.length) {
    target.innerHTML = '<p class="empty-copy">当前案件还没有事件，可在下方添加。</p>';
    return;
  }
  const stateById = new Map((currentEventRuntime?.event_states || []).map((item) => [String(item.definition?.id || item.state?.definition_id || ""), item.state?.status || "defined"]));
  target.innerHTML = selectedCaseEvents.map((item) => {
    const eventId = String(item.event_id || item.id || "");
    const status = stateById.get(eventId) || "defined";
    const scope = item.visibility === "dm_hidden" ? "仅 DM 可见" : item.visibility === "player" ? `指定玩家：${viewerNames(item.viewers).join("、") || "未选择"}` : "所有玩家公开";
    return `<article class="event-card"><div class="panel-heading"><h3>${escapeHtml(item.name || "未命名事件")}</h3><span class="badge ${status}">${eventStatusLabel(status)}</span></div><p>${escapeHtml(item.description || "暂无事件描述")}</p><div class="event-visibility">${escapeHtml(scope)}</div><div class="button-row"><button class="secondary" data-edit-case-event="${escapeHtml(eventId)}">编辑权限</button></div></article>`;
  }).join("");
  target.querySelectorAll("[data-edit-case-event]").forEach((button) => button.addEventListener("click", () => beginEventEdit(button.dataset.editCaseEvent)));
}

function beginEventEdit(eventId) {
  const item = selectedCaseEvents.find((event) => String(event.event_id || event.id || "") === String(eventId));
  if (!item) return;
  const name = document.getElementById("eventName");
  name.value = item.name || "";
  name.disabled = true;
  document.getElementById("eventDescription").value = item.description || "";
  document.getElementById("eventVisibility").value = item.visibility || "public";
  const submit = document.getElementById("addEvent");
  submit.dataset.editEventId = eventId;
  submit.textContent = "保存事件权限";
  renderEventViewerOptions(item.viewers || []);
}

function resetEventEditor() {
  const name = document.getElementById("eventName");
  name.value = "";
  name.disabled = false;
  document.getElementById("eventDescription").value = "";
  document.getElementById("eventVisibility").value = "public";
  document.getElementById("eventViewerField")?.classList.add("hidden");
  const submit = document.getElementById("addEvent");
  delete submit.dataset.editEventId;
  submit.textContent = "添加到当前案件";
}

async function createCase() {
  const title = document.getElementById("caseTitle").value.trim();
  const publicIntro = document.getElementById("caseIntro").value.trim();
  if (!title) {
    setStatus("caseStatus", "Failed: Enter a case title.");
    return;
  }
  setStatus("caseStatus", "Loading...");
  try {
    const result = await api("/api/cases", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({title, public_intro: publicIntro, participant_id: currentParticipantId("dm")}),
    });
    selectedCaseId = result.case.case_id;
    document.getElementById("caseTitle").value = "";
    document.getElementById("caseIntro").value = "";
    await loadCases({showLoading: false, finalStatus: `Success: saved ${result.case.case_id}`});
  } catch (error) {
    setStatus("caseStatus", `Failed: ${humanError(error.message)}`);
  }
}

async function importSampleCase() {
  setStatus("caseStatus", "Loading...");
  try {
    const result = await api("/api/cases/import-sample", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({participant_id: currentParticipantId("dm")}),
    });
    selectedCaseId = result.case.case_id;
    await loadCases({showLoading: false, finalStatus: "Success"});
    return true;
  } catch (error) {
    setStatus("caseStatus", `Failed: ${humanError(error.message)}`);
    return false;
  }
}

async function updateSelectedCase(path, payload, clearIds) {
  if (!selectedCaseId) {
    setStatus("caseStatus", `Failed: ${TEXT.noCaseSelected}`);
    return;
  }
  setStatus("caseStatus", "Loading...");
  try {
    await api(`/api/cases/${encodeURIComponent(selectedCaseId)}/${path}`, {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({participant_id: currentParticipantId("dm"), ...payload}),
    });
    clearIds.forEach((id) => {
      const target = document.getElementById(id);
      if (target) target.value = "";
    });
    await loadCases({showLoading: false, finalStatus: "Success"});
  } catch (error) {
    setStatus("caseStatus", `Failed: ${humanError(error.message)}`);
  }
}

function addLocation() {
  return updateSelectedCase(
    "locations",
    {
      name: document.getElementById("locationName").value.trim(),
      public_description: document.getElementById("locationPublic").value.trim(),
      hidden_note: document.getElementById("locationHidden").value.trim(),
      visibility: "public",
    },
    ["locationName", "locationPublic", "locationHidden"]
  );
}

function addClue() {
  return updateSelectedCase("clues", {text: document.getElementById("clueText").value.trim(), visibility: "public"}, ["clueText"]);
}

function addHidden() {
  return updateSelectedCase("hidden", {text: document.getElementById("hiddenText").value.trim()}, ["hiddenText"]);
}

function addEvent() {
  const name = document.getElementById("eventName").value.trim();
  if (!name) {
    setStatus("caseStatus", "请输入事件名称。");
    return;
  }
  const visibility = selected(document.getElementById("eventVisibility")) || "public";
  const viewers = visibility === "player" ? Array.from(document.querySelectorAll("#eventViewers input:checked")).map((item) => item.value) : [];
  if (visibility === "player" && !viewers.length) {
    setStatus("caseStatus", "指定玩家可见时，至少勾选一名当前房间玩家。");
    return;
  }
  const editEventId = document.getElementById("addEvent").dataset.editEventId || "";
  return updateSelectedCase(editEventId ? `events/${encodeURIComponent(editEventId)}` : "events",
    {name, description: document.getElementById("eventDescription").value.trim(), visibility, viewers},
    []).then((ok) => { if (ok) resetEventEditor(); });
}

async function startCaseSession() {
  if (!selectedCaseId) {
    setStatus("caseStatus", `Failed: ${TEXT.noCaseSelected}`);
    return;
  }
  const participants = (window.TRPG_PARTICIPANTS || []).map((item) => item.participant_id).filter(Boolean);
  setStatus("caseStatus", "Loading...");
  setStatus("caseStartResult", "Loading...");
  try {
    const result = await api(`/api/cases/${encodeURIComponent(selectedCaseId)}/start`, {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({
        title: document.getElementById("caseSessionTitle").value.trim(),
        participant_id: currentParticipantId("dm"),
        participants,
      }),
    });
    const sessionId = result.session?.session_id || "";
    document.getElementById("caseStartResult").textContent = pretty(result.session || result);
    document.getElementById("caseSessionTitle").value = "";
    await refreshSessionOptions(sessionId);
    await loadDashboard();
    setStatus("caseStatus", "Success");
  } catch (error) {
    const readable = humanError(error.message);
    setStatus("caseStatus", `Failed: ${readable}`);
    setStatus("caseStartResult", `Failed: ${readable}`);
  }
}

function showEmptyState(isDM) {
  const message = isDM ? TEXT.noSession : TEXT.noSessionPlayer;
  const empty = document.getElementById(isDM ? "dmEmptyState" : "playerEmptyState");
  if (empty) { empty.classList.remove("hidden"); setStatus(isDM ? "dmEmptyMessage" : "playerEmptyMessage", isDM ? "请选择主持人与 Session，或先创建 Case。" : "请先创建或选择角色；Session 尚未开始时仍可使用角色大厅。"); }
  document.getElementById("scene").textContent = message;
  const history = document.getElementById("history");
  if (history) history.innerHTML = `<li>${message}</li>`;
  if (isDM) {
    document.getElementById("players").textContent = message;
    document.getElementById("events").textContent = message;
    setHiddenInfoText(message);
    const rawReplay = document.getElementById("rawReplay");
    if (rawReplay) rawReplay.textContent = message;
    const actionQueue = document.getElementById("actionQueue");
    if (actionQueue) actionQueue.innerHTML = `<li>${message}</li>`;
    const target = document.getElementById("feedbackTarget");
    if (target) target.innerHTML = "";
  } else {
    document.getElementById("character").textContent = message;
    const sessionState = document.getElementById("sessionState");
    if (sessionState) sessionState.textContent = message;
    renderFeedback([]);
    renderPlayerMessages([]);
    renderMessageTargets([]);
  }
}

function showError(isDM, message) {
  const text = humanError(message);
  showToast(text, "error");
  document.getElementById("scene").textContent = text;
  const history = document.getElementById("history");
  if (history) history.innerHTML = `<li>${escapeHtml(text)}</li>`;
  if (isDM) {
    document.getElementById("players").textContent = text;
    document.getElementById("events").textContent = text;
    setHiddenInfoText(text);
  } else {
    document.getElementById("character").textContent = text;
    const sessionState = document.getElementById("sessionState");
    if (sessionState) sessionState.textContent = text;
  }
}

function escapeHtml(value) {
  return String(value)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");
}

async function submitFeedback() {
  const status = document.getElementById("feedbackStatus");
  const target = document.getElementById("feedbackTarget");
  const text = document.getElementById("feedbackText");
  const toParticipantId = selected(target);
  const message = text?.value.trim() || "";
  if (!toParticipantId || !message) {
    status.textContent = "Choose a recipient and enter feedback.";
    return;
  }
  try {
    await submitDmRuntimeAction({
      action_type: ["__all__", "__all_with_ai__"].includes(toParticipantId) ? "group_feedback" : "player_feedback",
      target_participant_id: ["__all__", "__all_with_ai__"].includes(toParticipantId) ? "" : toParticipantId,
      target_participant_ids: toParticipantId === "__all_with_ai__" ? Array.from(document.getElementById("feedbackTarget").options).map(o=>o.value).filter(v=>v&&!v.startsWith("__")) : [],
      content: message,
    });
    text.value = "";
    status.textContent = "Sent";
    await loadDashboard();
  } catch (error) {
    status.textContent = `Error: ${error.message}`;
  }
}

async function submitDmRuntimeAction(action) {
  return api("/api/dm/actions", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({
      session_id: selected(document.getElementById("session")),
      participant_id: currentParticipantId("dm"),
      controller_type: "human_dm_controller",
      ...action,
    }),
  });
}

function syncCheckActorFromTarget() {
  const target = document.getElementById("checkTarget");
  const actor = document.getElementById("checkActorId");
  if (!target || !actor) return;
  const option = target.options[target.selectedIndex];
  const actorId = option?.dataset?.actorId || "";
  if (actorId && !actor.value) actor.value = actorId;
}

function checkPayload() {
  return {
    session_id: selected(document.getElementById("session")),
    participant_id: currentParticipantId("dm"),
    target_participant_id: selected(document.getElementById("checkTarget")),
    actor_id: document.getElementById("checkActorId")?.value.trim() || "",
    stat: selected(document.getElementById("checkStat")),
    situational_modifier: Number(document.getElementById("checkModifier")?.value || 0),
    purpose: document.getElementById("checkPurpose")?.value.trim() || "",
    visibility: selected(document.getElementById("checkVisibility")) || "player",
    queue_id: window.TRPG_SELECTED_QUEUE_ID || "",
  };
}

async function submitCheckRequest() {
  const status = document.getElementById("checkStatus");
  try {
    const result = await api("/api/checks/request", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(checkPayload()),
    });
    if (status) status.textContent = pretty(result.request || result);
    await loadDashboard();
  } catch (error) {
    if (status) status.textContent = `Error: ${humanError(error.message)}`;
  }
}

async function submitPerformCheck() {
  return submitActionReview("check");
}

async function submitActionReview(decision) {
  const status = document.getElementById("checkStatus");
  const payload = checkPayload();
  payload.decision = decision;
  payload.reason = document.getElementById("rejectReason")?.value.trim() || "";
  if (!payload.queue_id) {
    if (status) status.textContent = "\u8bf7\u5148\u70b9\u51fb\u4e00\u9879\u5f85\u5ba1\u6838\u884c\u52a8\u3002";
    return;
  }
  try {
    const result = await api("/api/actions/review", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(payload),
    });
    if (status) {
      const check = result.resolution?.check;
      status.textContent = check
        ? `D100=${check.roll?.result} / \u9608\u503c=${check.threshold?.final_threshold} / ${outcomeLabel(check.classification?.outcome)} / ${check.random_source}`
        : decision === "reject" ? "\u5df2\u9a73\u56de\u5e76\u901a\u77e5\u73a9\u5bb6\u3002" : "\u884c\u52a8\u5df2\u901a\u8fc7\u5e76\u5904\u7406\u3002";
    }
    window.TRPG_SELECTED_QUEUE_ID = "";
    window.TRPG_SELECTED_REVIEW = null;
    await loadDashboard();
  } catch (error) {
    if (status) status.textContent = `Error: ${humanError(error.message)}`;
  }
}

async function submitRollD100() {
  const status = document.getElementById("checkStatus");
  const payload = checkPayload();
  try {
    const result = await api("/api/rolls/d100", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(payload),
    });
    if (status) status.textContent = pretty(result.roll || result);
    await loadDashboard();
  } catch (error) {
    if (status) status.textContent = `Error: ${humanError(error.message)}`;
  }
}

async function submitRandomStatus(statusType) {
  const status = document.getElementById("checkStatus");
  try {
    const result = await api("/api/rolls/random-status", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({
        session_id: selected(document.getElementById("session")),
        participant_id: currentParticipantId("dm"),
        status_type: statusType,
      }),
    });
    if (status) status.textContent = pretty(result.roll || result);
    if (selected(document.getElementById("session"))) await loadDashboard();
    else await loadPreplayHiddenInfo();
  } catch (error) {
    if (status) status.textContent = `Error: ${humanError(error.message)}`;
  }
}

async function submitSessionLuck() {
  const status = document.getElementById("checkStatus");
  try {
    const result = await api("/api/luck/session", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({session_id: selected(document.getElementById("session")), participant_id: currentParticipantId("dm")}),
    });
    if (status) status.textContent = pretty(result.luck || result);
    await loadDashboard();
  } catch (error) {
    if (status) status.textContent = `Error: ${humanError(error.message)}`;
  }
}

async function submitNarration() {
  const status = document.getElementById("dmRuntimeStatus");
  const text = document.getElementById("narrationText");
  const content = text?.value.trim() || "";
  if (!content) {
    status.textContent = "Enter public narration.";
    return;
  }
  try {
    await submitDmRuntimeAction({action_type: "public_narration", content});
    text.value = "";
    status.textContent = "Narrated";
    showToast("公开叙事已发布", "success");
    await loadDashboard();
  } catch (error) {
    status.textContent = `Error: ${error.message}`;
  }
}

async function submitEventRuntime(actionType, eventId) {
  const status = document.getElementById("dmRuntimeStatus");
  if (!eventId) {
    if (status) status.textContent = "请选择一个案件事件。";
    return;
  }
  try {
    await submitDmRuntimeAction({action_type: actionType, event_id: eventId, content: ""});
    if (status) status.textContent = actionType === "trigger_event" ? "事件已触发。" : "事件已结束。";
    await loadDashboard();
  } catch (error) {
    if (status) status.textContent = `操作失败：${humanError(error.message)}`;
  }
}

async function loadEventRuntime() {
  const target = document.getElementById("events");
  const hint = document.getElementById("eventRuntimeHint");
  const badge = document.getElementById("eventRuntimeStatus");
  if (!target) return;
  const participantId = currentParticipantId("dm");
  const sessionId = selected(document.getElementById("session"));
  if (!participantId || !sessionId) {
    currentEventRuntime = null;
    if (badge) badge.textContent = "未启动";
    if (hint) hint.textContent = "启动房间后即可触发案件事件。";
    target.innerHTML = '<p class="empty-copy">当前没有运行中的 Session。</p>';
    renderCaseEvents();
    return;
  }
  try {
    const data = await api(`/api/events/runtime?participant_id=${encodeURIComponent(participantId)}&session_id=${encodeURIComponent(sessionId)}`);
    currentEventRuntime = data;
    const stateById = new Map((data.event_states || []).map((item) => [String(item.definition?.id || item.state?.definition_id || ""), item.state?.status || "defined"]));
    const definitions = data.definitions || [];
    if (badge) badge.textContent = `${definitions.length} 个`;
    if (!definitions.length) {
      if (hint) hint.textContent = "当前案件还没有事件，可在案件页添加。";
      target.innerHTML = '<p class="empty-copy">当前案件还没有事件，可在案件页添加。</p>';
    } else {
      if (hint) hint.textContent = "在这里推进当前 Session 的事件；事件内容在案件页维护。";
      target.innerHTML = definitions.map((item) => {
        const eventId = String(item.id || "");
        const eventStatus = stateById.get(eventId) || "defined";
        const action = eventStatus === "defined"
          ? `<button data-event-action="trigger_event" data-event-id="${escapeHtml(eventId)}">触发事件</button>`
          : eventStatus === "active"
            ? `<button class="secondary" data-event-action="resolve_event" data-event-id="${escapeHtml(eventId)}">结束事件</button>`
            : "";
        return `<article class="event-card"><div class="panel-heading"><h3>${escapeHtml(item.name || "未命名事件")}</h3><span class="badge ${eventStatus}">${eventStatusLabel(eventStatus)}</span></div><p>${escapeHtml(item.description || "暂无事件描述")}</p>${action ? `<div class="button-row">${action}</div>` : ""}</article>`;
      }).join("");
      target.querySelectorAll("[data-event-action]").forEach((button) => button.addEventListener("click", () => submitEventRuntime(button.dataset.eventAction, button.dataset.eventId)));
    }
    renderCaseEvents();
  } catch (error) {
    currentEventRuntime = null;
    if (badge) badge.textContent = "加载失败";
    if (hint) hint.textContent = "事件运行状态加载失败。";
    target.innerHTML = `<p class="empty-copy">加载失败：${escapeHtml(humanError(error.message))}</p>`;
    renderCaseEvents();
  }
}

async function submitPlayerMessage() {
  const status = document.getElementById("messageStatus");
  const target = document.getElementById("messageTarget");
  const text = document.getElementById("messageText");
  const toParticipantId = selected(target);
  const message = text?.value.trim() || "";
  if (!toParticipantId || !message) {
    status.textContent = "Choose a player and enter a message.";
    return;
  }
  try {
    await api("/api/messages", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({
        session_id: selected(document.getElementById("session")),
        participant_id: selected(document.getElementById("participant")),
        to_participant_id: toParticipantId,
        message,
      }),
    });
    text.value = "";
    status.textContent = "Sent";
    await loadDashboard();
  } catch (error) {
    status.textContent = `Error: ${error.message}`;
  }
}

async function submitAction() {
  const status = document.getElementById("status");
  const participantId = selected(document.getElementById("participant"));
  const sessionId = selected(document.getElementById("session"));
  const intent = document.getElementById("intent").value.trim();
  const purpose = document.getElementById("purpose").value.trim();
  const requestedCheck = selected(document.getElementById("requestedCheck"));
  const talentUse = Boolean(document.getElementById("useTalentAbility")?.checked);
  const context = await api(`/api/context?participant_id=${encodeURIComponent(participantId)}`);
  const actorId = context.access_context.controlled_character_ids[0] || context.access_context.character_id || "";
  if (!intent || !actorId) {
    status.textContent = actorId ? "请输入行动内容。" : "当前角色尚未绑定。";
    return;
  }
  const submit = document.getElementById("submit");
  setBusy(submit, true, "提交中…");
  try {
    const result = await api("/api/actions", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({
        session_id: sessionId,
        participant_id: participantId,
        actor_type: "character",
        actor_id: actorId,
        action_type: "player_action",
        intent,
        purpose,
        requested_check: {requested: Boolean(requestedCheck), stat: requestedCheck, reason: purpose},
        details: {purpose, talent_use: talentUse},
        source: "web_player_v12",
        visibility: "public",
      }),
    });
    const accepted = result.processed?.result?.accepted;
    status.textContent = accepted ? "行动已提交" : "行动未被接受";
    document.getElementById("intent").value = "";
    document.getElementById("purpose").value = "";
    document.getElementById("requestedCheck").value = "";
    if(document.getElementById("useTalentAbility")) document.getElementById("useTalentAbility").checked = false;
    await loadDashboard();
    document.getElementById("history")?.lastElementChild?.scrollIntoView({behavior:"smooth",block:"end"});
    showToast(accepted ? "行动已提交" : "行动未被接受", accepted ? "success" : "error");
  } catch (error) {
    status.textContent = humanError(error.message);
    showToast(humanError(error.message), "error");
  } finally {
    setBusy(submit, false);
  }
}

async function submitMoveRequest() {
  const status = document.getElementById("moveStatus");
  const select = document.getElementById("moveTarget");
  const option = select?.options[select.selectedIndex];
  const participantId = currentParticipantId("player");
  const sessionId = selected(document.getElementById("session"));
  if (!option?.value) { if (status) status.textContent = "没有可申请的案件地点。"; return; }
  try {
    const context = await api(`/api/context?participant_id=${encodeURIComponent(participantId)}`);
    const actorId = context.access_context.controlled_character_ids[0] || context.access_context.character_id || "";
    if (!actorId) throw new Error("当前角色尚未绑定。");
    await api("/api/actions", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({session_id: sessionId, participant_id: participantId, actor_type: "character", actor_id: actorId,
        action_type: "move_request", intent: `申请移动到 ${option.textContent}`, target_location: {location_id: option.value, name: option.textContent},
        requested_check: {requested: false}, visibility: "player", source: "web_player_location_v1"}),
    });
    if (status) status.textContent = "移动申请已提交，等待 DM 审核。";
    await loadDashboard();
  } catch (error) {
    if (status) status.textContent = `Error: ${humanError(error.message)}`;
  }
}

const trpgBootScript = document.currentScript;
if (trpgBootScript?.dataset?.trpgApp) {
  window.TRPG_APP = trpgBootScript.dataset.trpgApp;
  startApp();
}
