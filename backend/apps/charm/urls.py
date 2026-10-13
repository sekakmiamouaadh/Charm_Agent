from django.urls import path, register_converter
from . import app_views, automation_views, device_views, home_assistant_views, live_views, local_voice_views, schedule_views, views
from .url_converters import HomeAssistantUUIDConverter
from . import diagnostic_views

register_converter(HomeAssistantUUIDConverter, "ha_uuid")

app_name = "charm"
urlpatterns = [
    path("debug/status/", diagnostic_views.status, name="debug_status"),
    path("debug/settings/", diagnostic_views.settings, name="debug_settings"),
    path("debug/events/", diagnostic_views.events, name="debug_events"),
    path("home-assistant/setup/", home_assistant_views.setup, name="ha_setup"),
    path("home-assistant/<ha_uuid:pk>/settings/", home_assistant_views.settings_action, name="ha_settings"),
    path("home-assistant/<ha_uuid:pk>/sync/", home_assistant_views.sync, name="ha_sync"),
    path("home-assistant/<ha_uuid:pk>/states/", home_assistant_views.states, name="ha_states"),
    path("home-assistant/<ha_uuid:pk>/poll/", home_assistant_views.poll, name="ha_poll"),
    path("home-assistant/<ha_uuid:pk>/commands/<ha_uuid:command_id>/", home_assistant_views.command, name="ha_command"),
    path("app/", app_views.entry, name="app_entry"),
    path("app/manifest.webmanifest", app_views.manifest, name="app_manifest"),
    path("", views.workspace, name="workspace"),
    path("usage/", views.usage, name="usage"),
    path("voice/sessions/", live_views.sessions, name="voice_sessions"),
    path("voice/usage/", live_views.usage, name="voice_usage"),
    path("voice/history/", live_views.history, name="voice_history"),
    path("voice/sessions/<uuid:pk>/close/", live_views.close, name="voice_close"),
    path("voice/sessions/<uuid:pk>/ready/", live_views.ready, name="voice_ready"),
    path("voice/sessions/<uuid:pk>/replies/", live_views.replies, name="voice_replies"),
    path("voice/sessions/<uuid:pk>/replies/<uuid:reply_id>/audio/", live_views.reply_audio, name="voice_reply_audio"),
    path("voice/sessions/<uuid:pk>/replies/<uuid:reply_id>/ack/", live_views.reply_ack, name="voice_reply_ack"),
    path("voice/local/", local_voice_views.page, name="local_voice_page"),
    path("voice/local/token/", local_voice_views.token, name="local_voice_token"),
    path("voice/local/agent/v1/chat/completions", local_voice_views.proxy_chat,
         name="local_voice_agent_chat"),
    path("voice/local/agent/v1/models", local_voice_views.proxy_models,
         name="local_voice_agent_models"),
    path("voice/local/agent/cancel/", local_voice_views.proxy_cancel,
         name="local_voice_agent_cancel"),
    path("devices/sync/", device_views.sync_devices, name="device_sync"),
    path("devices/commands/<str:pk>/result/", device_views.command_result, name="device_command_result"),
    path("automations/events/", automation_views.events, name="automation_events"),
    path("automations/events/receipt/", automation_views.receipt, name="automation_receipt"),
    path("automations/events/acknowledge/", automation_views.acknowledge, name="automation_acknowledge"),
    path("automations/pending-schedules/", schedule_views.pending, name="pending_notification_schedules"),
    path("conversations/", views.conversations, name="conversations"),
    path("conversations/<uuid:pk>/", views.conversation, name="conversation"),
    path("conversations/<uuid:pk>/messages/", views.messages, name="messages"),
    path("conversations/<uuid:pk>/reply/", views.reply, name="reply"),
    path("plans/<uuid:pk>/", views.download_plan, name="plan"),
]
