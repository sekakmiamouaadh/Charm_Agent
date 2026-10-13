"""Matter receipts avoid redundant reads without changing wait or evidence rules."""
import json
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from .. import home_tools
from ..models import DeviceCommand, HomeDevice


class ReceiptClock:
    def __init__(self, report=None):
        self.elapsed = 0.0
        self.intervals = []
        self.report = report

    def monotonic(self):
        return self.elapsed

    def sleep(self, interval):
        self.elapsed += interval
        self.intervals.append(interval)
        if self.report is not None:
            self.report()


class ToolReceiptLatencyTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("fictional-receipt-owner")
        self.light = HomeDevice.objects.create(
            user=self.user, installation_id=uuid4(), node_id="1", name="Fictional lamp",
            kind="light", supports_on_off=True, is_on=False,
            last_seen_at=timezone.now(), observed_at=timezone.now(),
        )

    def control(self):
        return json.loads(home_tools.control_light(
            self.user.pk, str(self.light.pk), "power", 1))

    def test_observed_receipt_uses_command_evidence_despite_a_later_device_change(self):
        observed_at = None

        def report():
            nonlocal observed_at
            observed_at = timezone.now()
            DeviceCommand.objects.filter(device=self.light).update(
                status=DeviceCommand.Status.SUCCEEDED, observed_value=1,
                observed_at=observed_at, finished_at=observed_at,
            )
            # The receipt proves what happened after this command, even if a
            # later physical change makes the device's current state different.
            HomeDevice.objects.filter(pk=self.light.pk).update(
                is_on=False, observed_at=observed_at + timedelta(seconds=1),
            )

        clock = ReceiptClock(report)
        with patch.object(home_tools, "time", clock), \
                patch.object(home_tools, "close_old_connections"):
            # Admission adds one account lock plus a savepoint/release to the
            # device lookup, insert, two reports and receipt read. It still
            # performs no redundant device-state read after the receipt.
            with self.assertNumQueries(8):
                receipt = self.control()

        self.assertEqual(receipt["status"], "observed")
        self.assertEqual(receipt["observed_value"], "on")
        self.assertEqual(receipt["observed_at"], observed_at.isoformat())
        self.assertEqual(clock.intervals, [0.25])

    def test_accepted_failed_and_expired_receipts_stop_waiting_without_claiming_state(self):
        for status, expected in (
            (DeviceCommand.Status.ACCEPTED, "accepted"),
            (DeviceCommand.Status.FAILED, "failed"),
            (DeviceCommand.Status.EXPIRED, "expired"),
        ):
            with self.subTest(status=status):
                def report():
                    DeviceCommand.objects.filter(
                        device=self.light, status=DeviceCommand.Status.PENDING,
                    ).update(status=status)

                clock = ReceiptClock(report)
                with patch.object(home_tools, "time", clock), \
                        patch.object(home_tools, "close_old_connections"):
                    # Account lock and savepoint/release, device lookup,
                    # command insert, report and command status.
                    with self.assertNumQueries(7):
                        receipt = self.control()

                self.assertEqual(receipt["status"], expected)
                self.assertIsNone(receipt["observed_value"])
                self.assertIsNone(receipt["observed_at"])
                self.assertEqual(clock.intervals, [0.25])

    def test_slow_controller_keeps_the_same_bounded_wait_and_queued_receipt(self):
        clock = ReceiptClock()
        with patch.object(home_tools, "time", clock), \
                patch.object(home_tools, "close_old_connections"):
            receipt = self.control()

        self.assertEqual(clock.elapsed, home_tools.COMMAND_RECEIPT_WAIT_SECONDS)
        self.assertEqual(receipt["status"], "queued")
        self.assertIsNone(receipt["observed_value"])
        self.assertEqual(DeviceCommand.objects.get(pk=receipt["command_id"]).status,
                         DeviceCommand.Status.PENDING)
