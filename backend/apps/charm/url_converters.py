"""Home Assistant UUID compatibility for Foundation's uppercase UUID strings."""
from django.urls.converters import UUIDConverter


class HomeAssistantUUIDConverter(UUIDConverter):
    # Keep typed UUID validation and canonical reverse URLs. Existing iOS
    # releases emit uppercase hex; Django's default UUID converter rejects it.
    regex = "[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
