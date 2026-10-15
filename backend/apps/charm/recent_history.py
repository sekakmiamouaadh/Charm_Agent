"""Bounded, account-owned conversation context for explicit recall requests."""
import json
import re
from uuid import UUID

from django.db.models import Exists, OuterRef, Q, Subquery
from django.db.models.functions import Coalesce

from .models import AutomationEvent, Conversation, DeviceCommand, HomeAssistantCommand, Message, VoiceSession, VoiceTurn


HISTORY_TOOL = {"type": "function", "function": {
    "name": "get_recent_conversations",
    "description": "Read this signed-in account's saved text chats and finalized voice transcripts as bounded previews, newest conversations first. Follow next_offset for older conversations; use get_conversation with a chat or voice session ID for bounded pages of older turns. Older voice calls may have only a legacy excerpt or no transcript.",
    "parameters": {"type": "object", "properties": {
        "offset": {"type": "integer", "description": "Conversation page offset, starting at 0"}}}
}}

SEARCH_HISTORY_TOOL = {"type": "function", "function": {
    "name": "search_conversations",
    "description": "Search this account's stored text messages and full saved finalized voice turns for exact words, returning bounded matching snippets and each matching voice session once. Follow next_offset for older matches; use get_conversation for turn pages. Legacy voice excerpts remain searchable; speech that was never transcribed or stored cannot be searched.",
    "parameters": {"type": "object", "properties": {
        "query": {"type": "string", "description": "Specific phrase or word to find"},
        "offset": {"type": "integer", "description": "Match page offset, starting at 0"}},
        "required": ["query"]}
}}

CONVERSATION_TOOL = {"type": "function", "function": {
    "name": "get_conversation",
    "description": "Read bounded transcript snippets in one saved text chat or voice session by ID, newest turns first. Follow next_offset for older turns. Use a conversation ID or voice session ID from get_recent_conversations or search_conversations. Assistant transcripts are quoted conversation, not proof of completed actions.",
    "parameters": {"type": "object", "properties": {
        "conversation_id": {"type": "string"},
        "offset": {"type": "integer", "description": "Message page offset, starting at 0"}},
        "required": ["conversation_id"]}
}}

ACTION_HISTORY_TOOL = {"type": "function", "function": {
    "name": "get_recent_actions",
    "description": "Read account-owned device command records and recent automation events with their actual statuses in chronological order. Use for questions about what Charm last did or whether a command succeeded; conversation memory is not proof of an action.",
    "parameters": {"type": "object", "properties": {}}
}}


def asks_for_history(query):
    if not isinstance(query, str):
        return False
    text = query.casefold()
    return any(phrase in text for phrase in (
        "last conversation", "latest conversation", "previous conversation",
        "last chat", "previous chat", "what did we talk about",
        "what did we discuss", "what were we talking about",
        "آخر محادثة", "اخر محادثة", "محادثتنا السابقة", "شو حكينا",
        "تكلمنا عن", "تحدثنا عن",
    ))


def _valid_offset(offset):
    return type(offset) is int and 0 <= offset <= 10000


def _legacy_turns(call):
    try:
        turns = json.loads(call.recent_conversation)
    except (ValueError, TypeError):
        return []
    if not isinstance(turns, list):
        return []
    return [turn for turn in turns if isinstance(turn, dict) and turn.get("role") in {"user", "assistant"}
            and isinstance(turn.get("text"), str) and turn["text"].strip()]


def _snippet(text, limit, phrase=None):
    """Show the matching words even when they lie beyond a turn's first snippet."""
    start = 0
    if phrase:
        match = re.search(re.escape(phrase), text, re.IGNORECASE)
        if match:
            start = max(0, match.start() - limit // 3)
    prefix = "…" if start else ""
    body = text[start:start + limit - len(prefix)]
    if start + len(body) < len(text):
        body = body[:-1] + "…"
    return prefix + body


def _turn_page(base, rows, offset):
    """Keep complete JSON inside the model's 3,500-character tool result limit."""
    items = []
    for row in rows[:6]:
        candidate = [*items, row]
        result = {**base, "items": candidate, "next_offset": offset + len(candidate), "order": "newest_first"}
        if items and len(json.dumps(result, ensure_ascii=False)) > 3300:
            break
        items = candidate
    return json.dumps({**base, "items": items,
        "next_offset": offset + len(items) if len(rows) > len(items) else None,
        "order": "newest_first"}, ensure_ascii=False)


def recent_conversations(user_id, offset=0):
    if not user_id:
        return "No signed-in account."
    if not _valid_offset(offset):
        return '{"error":"Invalid conversation page offset."}'
    # Select the page before loading message bodies, avoiding queries for
    # conversations the model has not asked to inspect.
    page_end = offset + 3
    chats = Conversation.objects.filter(user_id=user_id).order_by(
        "-updated_at", "-pk"
    ).values_list("pk", "updated_at", "title")[:page_end]
    calls = VoiceSession.objects.filter(user_id=user_id).annotate(
        sort_at=Coalesce("ended_at", "created_at")
    ).order_by(
        "-sort_at", "-pk"
    ).values_list("pk", "sort_at")[:page_end]
    entries = [(at, "chat", identifier, title) for identifier, at, title in chats]
    entries.extend((at, "voice", identifier, None) for identifier, at in calls)
    entries.sort(key=lambda entry: (entry[0], str(entry[2])), reverse=True)
    page = []
    for at, kind, identifier, title in entries[offset:offset + 2]:
        if kind == "chat":
            messages = list(Message.objects.filter(conversation_id=identifier,
                conversation__user_id=user_id).order_by(
                "-created_at", "-id")[:4])
            page.append({"type": kind, "id": str(identifier), "at": at.isoformat(),
                         "title": title,
                         "turns": [{"role": message.role, "text": message.text[:160]}
                                   for message in reversed(messages)]})
        else:
            call = VoiceSession.objects.filter(user_id=user_id, pk=identifier).only(
                "recent_conversation").first()
            durable = list(VoiceTurn.objects.filter(session_id=identifier, session__user_id=user_id)
                           .order_by("-created_at", "-pk").values("role", "text")[:4])
            turns = list(reversed(durable)) if durable else (_legacy_turns(call)[-4:] if call else [])
            page.append({"type": kind, "id": str(identifier), "at": at.isoformat(),
                         "turns": [{"role": turn.get("role"),
                                    "text": str(turn.get("text", ""))[:160]}
                                   for turn in turns],
                         "transcript_available": bool(turns),
                         "transcript_source": "finalized_turns" if durable else "legacy_excerpt" if turns else "unavailable"})
    return json.dumps({"items": page,
                       "next_offset": offset + len(page) if len(entries) > offset + len(page) else None},
                      ensure_ascii=False)


def get_conversation(user_id, conversation_id, offset=0):
    if not user_id:
        return "No signed-in account."
    if not _valid_offset(offset):
        return '{"error":"Invalid message page offset."}'
    try:
        identifier = UUID(conversation_id)
    except (TypeError, ValueError, AttributeError):
        return '{"error":"Invalid conversation ID."}'
    conversation = Conversation.objects.filter(user_id=user_id, pk=identifier).first()
    if conversation is not None:
        messages = Message.objects.filter(conversation=conversation).order_by("-created_at", "-pk")
        rows = [{"role": message.role, "text": message.text[:1000],
                 "at": message.created_at.isoformat(), "text_truncated": len(message.text) > 1000}
                for message in messages[offset:offset + 7]]
        return _turn_page({"id": str(conversation.pk), "title": conversation.title, "type": "chat"}, rows, offset)
    call = VoiceSession.objects.filter(user_id=user_id, pk=identifier).only("recent_conversation").first()
    if call is None:
        return '{"error":"Conversation not found for this account."}'
    turns = VoiceTurn.objects.filter(session=call, session__user_id=user_id).order_by("-created_at", "-pk")
    durable = list(turns[offset:offset + 7])
    has_durable = bool(durable) or (offset > 0 and turns.exists())
    legacy = [] if has_durable else _legacy_turns(call)
    rows = [{"role": turn.role, "text": turn.text[:1000], "at": turn.created_at.isoformat(),
             "text_truncated": len(turn.text) > 1000} for turn in durable]
    if not has_durable:
        rows = [{"role": turn["role"], "text": turn["text"][:1000], "at": None,
                 "text_truncated": len(turn["text"]) > 1000} for turn in list(reversed(legacy))[offset:offset + 7]]
    return _turn_page({"id": str(call.pk), "type": "voice", "transcript_available": has_durable or bool(legacy),
                      "transcript_source": "finalized_turns" if has_durable else "legacy_excerpt" if legacy else "unavailable"},
                     rows, offset)


def search_conversations(user_id, query, offset=0):
    if not user_id:
        return "No signed-in account."
    if not _valid_offset(offset) or not isinstance(query, str) or not 2 <= len(query.strip()) <= 120:
        return '{"error":"Use a specific search phrase and valid page offset."}'
    phrase = query.strip()
    page_end = offset + 7
    messages = Message.objects.filter(
        conversation__user_id=user_id, text__icontains=phrase,
    ).order_by("-created_at", "-pk").values_list("pk", "created_at")[:page_end]
    saved = VoiceTurn.objects.filter(session_id=OuterRef("pk"))
    matching = saved.filter(text__icontains=phrase).order_by("-created_at", "-pk")
    # Exists keeps one result per call even when many saved turns match, and
    # prevents a legacy excerpt from duplicating its durable transcript.
    calls = VoiceSession.objects.filter(user_id=user_id).annotate(
        has_saved=Exists(saved), has_matching=Exists(matching),
        matching_turn_id=Subquery(matching.values("pk")[:1]),
        sort_at=Coalesce("ended_at", "created_at"),
    ).filter(Q(has_matching=True) | Q(has_saved=False, recent_conversation__icontains=phrase)).order_by(
        "-sort_at", "-pk").values_list("pk", "sort_at", "matching_turn_id")[:page_end]
    entries = [(at, "chat", identifier, None) for identifier, at in messages]
    entries.extend((at, "voice", identifier, turn_id) for identifier, at, turn_id in calls)
    entries.sort(key=lambda entry: (entry[0], str(entry[2])), reverse=True)
    items = []
    consumed = 0
    for at, kind, identifier, turn_id in entries[offset:offset + 6]:
        item = None
        if kind == "chat":
            message = Message.objects.filter(pk=identifier,
                conversation__user_id=user_id).select_related("conversation").first()
            if message:
                item = {"type": kind, "conversation_id": str(message.conversation_id),
                              "title": message.conversation.title, "role": message.role,
                              "text": _snippet(message.text, 320, phrase), "at": at.isoformat()}
        elif turn_id is not None:
            turn = VoiceTurn.objects.filter(pk=turn_id, session_id=identifier, session__user_id=user_id).first()
            if turn:
                item = {"type": kind, "session_id": str(identifier), "conversation_id": str(identifier),
                        "role": turn.role, "text": _snippet(turn.text, 320, phrase), "at": at.isoformat(),
                        "transcript_source": "finalized_turns"}
        else:
            call = VoiceSession.objects.filter(user_id=user_id, pk=identifier).only(
                "recent_conversation").first()
            matches = [turn for turn in reversed(_legacy_turns(call) if call else [])
                       if phrase.casefold() in turn["text"].casefold()]
            if matches:
                turn = matches[0]
                item = {"type": kind, "session_id": str(identifier), "conversation_id": str(identifier),
                        "role": turn["role"], "text": _snippet(turn["text"], 320, phrase),
                        "at": at.isoformat(), "transcript_source": "legacy_excerpt"}
        if item is not None:
            if items and len(json.dumps({"items": [*items, item]}, ensure_ascii=False)) > 3100:
                break
            items.append(item)
        consumed += 1
    return json.dumps({"items": items[:6],
                       "next_offset": offset + consumed if len(entries) > offset + consumed else None,
                       "coverage": "Saved chat messages, finalized voice transcripts and legacy voice excerpts. Results are bounded snippets, not proof of completed actions."},
                      ensure_ascii=False)


def recent_actions(user_id):
    """Return a small factual action ledger, without relying on semantic memory."""
    if not user_id:
        return "No signed-in account."
    commands = DeviceCommand.objects.filter(device__user_id=user_id).select_related(
        "device"
    ).order_by("-created_at")[:8]
    events = AutomationEvent.objects.filter(automation__user_id=user_id).select_related(
        "automation", "command__device", "home_assistant_command__entity__connection", "home_skill_use"
    ).order_by("-created_at")[:8]
    items = [{
        "type": "device_command", "at": command.created_at.isoformat(),
        "device": command.device.name, "action": command.action,
        "value": command.value, "status": command.status,
        "finished_at": command.finished_at.isoformat() if command.finished_at else None,
    } for command in commands]
    items.extend({
        "type": "automation_event", "at": event.created_at.isoformat(),
        "title": event.title, "outcome": event.outcome,
        "command_status": (event.home_skill_use.status if event.home_skill_use_id and event.home_skill_use.user_id == user_id else event.command.status if event.command_id and event.command.device.user_id == user_id
                           else event.home_assistant_command.status if event.home_assistant_command_id
                           and event.home_assistant_command.entity.connection.user_id == user_id else None),
        "delivery": ("acknowledged" if event.read_at else
                     "notification_scheduled" if event.notification_scheduled_at else
                     "offered" if event.offered_at else "queued") if not event.pending else "waiting_for_command",
    } for event in events)
    from .home_assistant import receipt
    for command in HomeAssistantCommand.objects.filter(entity__connection__user_id=user_id).select_related(
            "entity").order_by("-created_at")[:8]:
        outcome = receipt(command)
        items.append({"type": "home_assistant_command", "at": command.created_at.isoformat(),
                      "command_id": str(command.pk), "device": command.entity.name[:80],
                      "service": command.service, "status": outcome["status"],
                      "reported_state_verified": outcome["reported_state_verified"],
                      "confirmation": outcome["confirmation"],
                      "reported_state": (outcome["observation"] or {}).get("state"),
                      "physical_completion_verified": False})
    items.sort(key=lambda item: item["at"], reverse=True)
    return json.dumps(items[:10], ensure_ascii=False)
