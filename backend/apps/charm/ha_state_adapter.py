"""Publish authenticated Home Assistant observations into shared automation state."""
import math
import re
from uuid import UUID

from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from .models import (Automation, EntityState, HomeAssistantConnection,
                     HomeAssistantEntity, IntegrationEntity)


KEY = re.compile(r"[A-Za-z0-9_.:-]{1,80}\Z")
MAX_ENTITIES = 20000


def _scalar(value):
    if isinstance(value, str):
        return value if len(value) <= 100 else None
    if type(value) is bool:
        return "true" if value else "false"
    if type(value) in (int, float):
        if type(value) is float and not math.isfinite(value):
            return None
        result = str(value)
        return result if len(result) <= 100 else None
    return None


def _values(observation):
    values = {}
    state = _scalar(observation.get("state"))
    if state is not None:
        values["state"] = state
    attributes = observation.get("attributes")
    if isinstance(attributes, dict):
        for key in sorted(key for key in attributes if isinstance(key, str)):
            if len(values) >= 64:
                break
            if key == "state" or not isinstance(key, str) or not KEY.fullmatch(key):
                continue
            value = _scalar(attributes[key])
            if value is not None:
                values[key] = value
    return values


def publish_states(connection_id, entity_ids=None, *, observations=None, baseline=False,
                   initialize_only=False):
    """Mirror owned scalar values, preserving ordered transitions and no-fire baselines.

    Callers handling ordered live events pass immutable observations inside their
    account-first report transaction. Inventory snapshots use initialize_only
    so a periodic baseline cannot consume a still-queued real transition.
    No external provider or memory request occurs on this path.
    """
    from .automations import publish_state

    connection = HomeAssistantConnection.objects.filter(pk=connection_id, enabled=True).first()
    if connection is None:
        return 0
    if observations is not None:
        if not isinstance(observations, list) or len(observations) > MAX_ENTITIES:
            raise ValueError("Invalid Home Assistant observation batch")
        identifiers = []
        for observation in observations:
            try:
                identifiers.append(UUID(str(observation["id"])))
            except (KeyError, TypeError, ValueError, AttributeError):
                raise ValueError("Invalid Home Assistant observation identity") from None
    elif entity_ids is not None:
        if len(entity_ids) > MAX_ENTITIES:
            raise ValueError("Invalid Home Assistant entity batch")
        identifiers = [UUID(str(value)) for value in entity_ids]
    else:
        identifiers = None
    with transaction.atomic():
        # Match scheduler/controller ordering and serialize one home's events.
        get_user_model().objects.select_for_update().only("pk").get(pk=connection.user_id)
        rows = HomeAssistantEntity.objects.filter(connection=connection, present=True)
        if identifiers is not None:
            rows = rows.filter(pk__in=identifiers)
        targets = {str(row.pk): row for row in rows.order_by("pk")[:MAX_ENTITIES]}
        if not targets:
            return 0
        if observations is None:
            observations = [{"id": key, "state": row.state, "attributes": row.attributes,
                             "observed_at": row.observed_at} for key, row in targets.items()]
        valid = []
        now = timezone.now()
        for observation in observations:
            identifier = str(UUID(str(observation["id"])))
            observed = observation.get("observed_at")
            if (identifier not in targets or targets[identifier].disabled
                    or observed is None or not timezone.is_aware(observed)
                    or observed > now):
                continue
            valid.append((identifier, observed, _values(observation)))
        IntegrationEntity.objects.bulk_create([
            IntegrationEntity(user_id=connection.user_id, provider="home_assistant",
                              external_id=key, name=(row.name or row.entity_id)[:100],
                              kind=row.domain[:40], metadata={"home_assistant_entity_id": key,
                              "domain": row.domain, "disabled": row.disabled},
                              last_seen_at=row.observed_at)
            for key, row in targets.items()
        ], ignore_conflicts=True, batch_size=500)
        mirrors = {row.external_id: row for row in IntegrationEntity.objects.filter(
            user_id=connection.user_id, provider="home_assistant", external_id__in=targets)}
        for key, mirror in mirrors.items():
            target = targets[key]
            mirror.name = (target.name or target.entity_id)[:100]
            mirror.kind = target.domain[:40]
            mirror.metadata = {"home_assistant_entity_id": key, "domain": target.domain,
                               "disabled": target.disabled}
            if target.observed_at and (not mirror.last_seen_at or target.observed_at > mirror.last_seen_at):
                mirror.last_seen_at = target.observed_at
        IntegrationEntity.objects.bulk_update(list(mirrors.values()),
            ["name", "kind", "metadata", "last_seen_at"], batch_size=500)
        existing = {(row.entity_id, row.key): row for row in EntityState.objects.filter(
            entity_id__in=[mirror.pk for mirror in mirrors.values()])}
        counts = {}
        for entity_id, _ in existing:
            counts[entity_id] = counts.get(entity_id, 0) + 1
        initial = {}
        for key, observed, values in valid:
            mirror = mirrors[key]
            for state_key, value in values.items():
                identity = (mirror.pk, state_key)
                if identity in existing or identity in initial or counts.get(mirror.pk, 0) >= 64:
                    continue
                initial[identity] = EntityState(entity=mirror, key=state_key, value=value,
                                                observed_at=observed)
                counts[mirror.pk] = counts.get(mirror.pk, 0) + 1
        # The first report initializes state without firing a newly discovered watch.
        EntityState.objects.bulk_create(list(initial.values()), ignore_conflicts=True, batch_size=500)
        if initialize_only:
            return 0
        existing = {(row.entity_id, row.key): row for row in EntityState.objects.filter(
            entity_id__in=[mirror.pk for mirror in mirrors.values()])}
        watched = set(Automation.objects.filter(user_id=connection.user_id, enabled=True,
            trigger=Automation.Trigger.STATE_CHANGE,
            entity_id__in=[mirror.pk for mirror in mirrors.values()]).values_list("entity_id", "state_key"))
        updates = {}
        fired = 0
        for key, observed, values in valid:
            mirror = mirrors[key]
            for state_key, value in values.items():
                identity = (mirror.pk, state_key)
                state = existing.get(identity)
                if state is None or observed <= state.observed_at:
                    continue
                if not baseline and identity in watched and value != state.value:
                    updates.pop(identity, None)
                    fired += publish_state(mirror, state_key, value, observed)
                else:
                    updates[identity] = state
                state.value = value
                state.observed_at = observed
        EntityState.objects.bulk_update(list(updates.values()), ["value", "observed_at"], batch_size=500)
        return fired
