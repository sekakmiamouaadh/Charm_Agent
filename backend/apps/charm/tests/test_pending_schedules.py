"""Advance reminder registration is private, bounded and has no delivery effects."""
import json
import time
from datetime import datetime, timedelta
from unittest.mock import patch
from uuid import uuid4
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.core import signing
from django.test import TestCase
from django.utils import timezone

from apps.accounts.models import BetaEnrollment
from .. import automations
from ..models import Automation, AutomationEvent, DeviceCommand


PATH = "/design-preview/charm/automations/pending-schedules/"


class PendingNotificationScheduleTests(TestCase):
    def setUp(self):
        self.user = self.account("pending-owner", "owner@example.com")
        self.other = self.account("pending-other", "other@example.com")
        self.client.force_login(self.user)

    def account(self, name, email):
        user = get_user_model().objects.create_user(name, email=email)
        BetaEnrollment.objects.create(user=user, email=email, verified_at=timezone.now())
        return user

    def rule(self, title="Call my sister", **kwargs):
        return Automation.objects.create(**{
            "user": self.user, "title": title, "trigger": Automation.Trigger.AT_TIME,
            "due_at": timezone.now() + timedelta(minutes=10), "actions": [], **kwargs,
        })

    def test_owned_reminder_has_stable_id_messages_and_aware_due_time(self):
        due = datetime.now(ZoneInfo("Asia/Dubai")) + timedelta(hours=1)
        rule = self.rule(due_at=due)
        response = self.client.get(PATH)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["schedules"], [{"id": str(rule.pk), "title": rule.title,
            "due_at": rule.due_at.astimezone(ZoneInfo("UTC")).isoformat(), "messages": [rule.title]}])
        self.assertEqual(datetime.fromisoformat(data["schedules"][0]["due_at"]), due)
        self.assertTrue(timezone.is_aware(datetime.fromisoformat(data["server_now"])))
        self.assertIsNone(data["next_cursor"])
        self.assertTrue(data["complete"])
        self.assertEqual(response["Cache-Control"], "private, no-store")
        self.assertEqual(self.client.get(PATH).json()["schedules"][0]["id"], str(rule.pk))

    def test_groups_all_five_notification_messages_without_device_claims(self):
        messages = [f"Reminder {index}" for index in range(5)]
        rule = self.rule(title="Evening reminders", actions=[
            {"tool": "notify_user", "message": message} for message in messages])
        schedule = self.client.get(PATH).json()["schedules"][0]
        self.assertEqual(schedule["id"], str(rule.pk))
        self.assertEqual(schedule["messages"], messages)
        self.assertEqual(set(schedule), {"id", "title", "due_at", "messages"})

    def test_other_accounts_cancellations_past_and_state_watches_are_excluded(self):
        visible = self.rule()
        self.rule(user=self.other, title="Private other-account reminder")
        self.rule(title="Cancelled reminder", enabled=False)
        self.rule(title="Past reminder", due_at=timezone.now() - timedelta(seconds=1))
        self.rule(title="State watch", trigger=Automation.Trigger.STATE_CHANGE, due_at=None)
        self.assertEqual([item["id"] for item in self.client.get(PATH).json()["schedules"]],
                         [str(visible.pk)])
        self.assertEqual(automations.cancel(self.user.pk, str(visible.pk)), "Automation cancelled.")
        self.assertEqual(self.client.get(PATH).json()["schedules"], [])

    def test_at_current_time_is_not_a_future_registration(self):
        at = timezone.now()
        rule = self.rule(due_at=at)
        Automation.objects.filter(pk=rule.pk).update(created_at=at - timedelta(seconds=1))
        with patch("apps.charm.schedule_views.timezone.now", return_value=at):
            self.assertEqual(self.client.get(PATH).json()["schedules"], [])

    def test_device_only_and_mixed_plans_do_not_become_local_device_receipts(self):
        control = {"tool": "control_home_device", "device_id": str(uuid4()),
                   "action": "power", "value": 0}
        self.rule(title="Light off", actions=[control])
        self.rule(title="Light routine", actions=[control,
            {"tool": "notify_user", "message": "Bedtime"}])
        self.assertEqual(self.client.get(PATH).json()["schedules"], [])
        self.assertFalse(DeviceCommand.objects.exists())

    def test_corrupt_or_unsupported_plans_are_not_registered(self):
        for index, actions in enumerate(({}, [{"tool": "house_speaker"}],
                [{"tool": "notify_user", "message": ""}],
                [{"tool": "notify_user", "message": "x" * 161}],
                [{"tool": "notify_user", "message": "Bad\nmessage"}],
                [{"tool": "notify_user", "message": "Okay"}] * 6)):
            self.rule(title=f"Invalid plan {index}", actions=actions)
        self.rule(title="Bad\nlegacy title")
        self.assertEqual(self.client.get(PATH).json()["schedules"], [])

    def test_read_has_no_execution_offering_or_acknowledgement_side_effects(self):
        rule = self.rule()
        event = AutomationEvent.objects.create(automation=rule, title="Earlier alert")
        self.client.get(PATH)
        rule.refresh_from_db()
        event.refresh_from_db()
        self.assertTrue(rule.enabled)
        self.assertIsNone(rule.last_fired_at)
        self.assertEqual(AutomationEvent.objects.count(), 1)
        self.assertIsNone(event.offered_at)
        self.assertIsNone(event.notification_scheduled_at)
        self.assertIsNone(event.read_at)
        self.assertFalse(DeviceCommand.objects.exists())

    def test_guest_unverified_revoked_and_inactive_accounts_are_denied(self):
        self.client.logout()
        self.assertEqual(self.client.get(PATH).status_code, 404)
        unverified = get_user_model().objects.create_user("not-confirmed", email="new@example.com")
        self.client.force_login(unverified)
        self.assertEqual(self.client.get(PATH).status_code, 404)
        self.client.force_login(self.user)
        BetaEnrollment.objects.filter(user=self.user).update(verified_at=None)
        self.assertEqual(self.client.get(PATH).status_code, 404)
        BetaEnrollment.objects.filter(user=self.user).update(verified_at=timezone.now())
        get_user_model().objects.filter(pk=self.user.pk).update(is_active=False)
        self.assertEqual(self.client.get(PATH).status_code, 404)

    def test_pagination_reaches_all_reminders_and_only_last_page_is_complete(self):
        expected = {str(self.rule(title=f"Reminder {index}").pk) for index in range(7)}
        collected, cursor, snapshot = [], None, None
        for _ in range(4):
            query = {"limit": "2"}
            if cursor:
                query["cursor"] = cursor
            data = self.client.get(PATH, query).json()
            self.assertLessEqual(len(data["schedules"]), 2)
            self.assertEqual(data["complete"], data["next_cursor"] is None)
            if snapshot is None:
                snapshot = data["server_now"]
            self.assertEqual(data["server_now"], snapshot)
            collected.extend(item["id"] for item in data["schedules"])
            cursor = data["next_cursor"]
            if cursor is None:
                break
        self.assertIsNone(cursor)
        self.assertEqual(set(collected), expected)
        self.assertEqual(len(collected), len(expected))

    def test_empty_nonfinal_page_advances_past_device_actions(self):
        self.rule(title="Device only", actions=[{"tool": "control_home_device"}])
        reminder = self.rule()
        first = self.client.get(PATH, {"limit": "1"}).json()
        self.assertEqual(first["schedules"], [])
        self.assertFalse(first["complete"])
        second = self.client.get(PATH, {"limit": "1", "cursor": first["next_cursor"]}).json()
        self.assertEqual([item["id"] for item in second["schedules"]], [str(reminder.pk)])
        self.assertTrue(second["complete"])

    def test_new_schedule_after_first_page_waits_for_next_reconciliation(self):
        first_rule = self.rule(title="First")
        second_rule = self.rule(title="Second")
        first = self.client.get(PATH, {"limit": "1"}).json()
        self.assertEqual(first["schedules"][0]["id"], str(first_rule.pk))
        late = self.rule(title="New after snapshot")
        second = self.client.get(PATH, {"limit": "1", "cursor": first["next_cursor"]}).json()
        self.assertEqual([item["id"] for item in second["schedules"]], [str(second_rule.pk)])
        self.assertTrue(second["complete"])
        self.assertIn(str(late.pk), [item["id"] for item in self.client.get(PATH).json()["schedules"]])

    def test_same_creation_timestamp_does_not_skip_or_repeat_rules(self):
        rules = [self.rule(title=f"Tied {index}") for index in range(4)]
        created_at = timezone.now() - timedelta(seconds=1)
        Automation.objects.filter(pk__in=[rule.pk for rule in rules]).update(created_at=created_at)
        first = self.client.get(PATH, {"limit": "2"}).json()
        second = self.client.get(PATH, {"limit": "2", "cursor": first["next_cursor"]}).json()
        ids = [item["id"] for item in first["schedules"] + second["schedules"]]
        self.assertEqual(len(ids), 4)
        self.assertEqual(set(ids), {str(rule.pk) for rule in rules})

    def test_invalid_limits_tampered_expired_and_cross_account_cursors_fail(self):
        self.rule(title="First")
        self.rule(title="Second")
        cursor = self.client.get(PATH, {"limit": "1"}).json()["next_cursor"]
        for limit in ("0", "-1", "51", "nope"):
            self.assertEqual(self.client.get(PATH, {"limit": limit}).status_code, 400)
        for invalid in ("", "not-a-cursor", cursor[:-1] + ("A" if cursor[-1] != "A" else "B"), "x" * 1025):
            self.assertEqual(self.client.get(PATH, {"cursor": invalid}).status_code, 400)
        payload = signing.loads(cursor, salt="charm.pending-notification-schedules.v1")
        with patch("django.core.signing.time.time", return_value=time.time() - 121):
            expired = signing.dumps(payload, salt="charm.pending-notification-schedules.v1", compress=True)
        self.assertEqual(self.client.get(PATH, {"cursor": expired}).status_code, 400)
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(PATH, {"cursor": cursor}).status_code, 400)

    def test_get_only(self):
        self.assertEqual(self.client.post(PATH, "{}", content_type="application/json").status_code, 405)

    def test_fired_event_links_rule_but_future_rule_ids_never_acknowledge_events(self):
        created = json.loads(automations.create(self.user.pk, {
            "title": "Call my sister", "trigger": "at_time", "delay_seconds": 60,
        }))
        rule = Automation.objects.get(pk=created["id"])
        self.assertEqual(self.client.get(PATH).json()["schedules"][0]["id"], str(rule.pk))
        automations.fire_due(now=rule.due_at)
        self.assertEqual(self.client.get(PATH).json()["schedules"], [])
        events = self.client.get("/design-preview/charm/automations/events/").json()["events"]
        self.assertEqual(events[0]["automation_id"], str(rule.pk))
        self.assertNotEqual(events[0]["id"], str(rule.pk))
        event = AutomationEvent.objects.get(pk=events[0]["id"])
        for stage in ("notification_scheduled", "acknowledged"):
            self.client.post("/design-preview/charm/automations/events/receipt/",
                json.dumps({"ids": [str(rule.pk)], "stage": stage}), content_type="application/json")
        event.refresh_from_db()
        self.assertIsNone(event.notification_scheduled_at)
        self.assertIsNone(event.read_at)
        self.client.post("/design-preview/charm/automations/events/receipt/",
            json.dumps({"ids": [str(event.pk)], "stage": "acknowledged"}), content_type="application/json")
        event.refresh_from_db()
        self.assertIsNotNone(event.read_at)
