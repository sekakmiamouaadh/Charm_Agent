"""Bounded, account-scoped access to PDFs the customer actually uploaded."""
import json
from uuid import UUID

from .models import Attachment
from .pdf_isolation import MAX_PDF_BYTES, inspect_pdf


PLAN_TOOLS = [
    {"type": "function", "function": {
        "name": "list_uploaded_plans",
        "description": "List this account's uploaded PDF plans. Follow next_offset for older files; a filename is not proof of a plan's contents.",
        "parameters": {"type": "object", "properties": {
            "offset": {"type": "integer", "description": "Page offset starting at 0"},
        }},
    }},
    {"type": "function", "function": {
        "name": "read_uploaded_plan",
        "description": "Read bounded extractable text from a PDF the customer uploaded. Use a plan_id from list_uploaded_plans and follow next_page. Scanned drawings may contain no extractable text; this tool does not perform OCR or infer dimensions from images.",
        "parameters": {"type": "object", "properties": {
            "plan_id": {"type": "string", "description": "Exact uploaded plan ID"},
            "start_page": {"type": "integer", "description": "One-based page number; defaults to 1"},
        }, "required": ["plan_id"]},
    }},
]


def list_uploaded_plans(user_id, offset=0):
    if type(offset) is not int or not 0 <= offset <= 10000:
        return '{"error":"Invalid plan page offset."}'
    query = Attachment.objects.filter(message__conversation__user_id=user_id).select_related(
        "message"
    ).order_by("-message__created_at", "-pk")
    rows = list(query[offset:offset + 11])
    return json.dumps({
        "items": [{"plan_id": str(item.pk), "name": item.name, "pages": item.pages,
                   "conversation_id": str(item.message.conversation_id)}
                  for item in rows[:10]],
        "next_offset": offset + 10 if len(rows) > 10 else None,
    }, ensure_ascii=False)


def read_uploaded_plan(user_id, plan_id, start_page=1):
    try:
        identifier = UUID(plan_id)
    except (TypeError, ValueError, AttributeError):
        return '{"error":"Invalid plan ID."}'
    if type(start_page) is not int or not 1 <= start_page <= 50:
        return '{"error":"Invalid page number."}'
    plan = Attachment.objects.filter(
        pk=identifier, message__conversation__user_id=user_id,
    ).first()
    if plan is None:
        return '{"error":"Plan not found for this account."}'
    if start_page > plan.pages:
        return '{"error":"Page is outside this plan."}'
    try:
        if plan.size > MAX_PDF_BYTES:
            raise ValueError
        with plan.file.open("rb") as stream:
            parsed = inspect_pdf(stream.read(MAX_PDF_BYTES + 1), start_page)
    except Exception:
        # Do not expose storage paths or parser exception text to the model.
        return '{"error":"Plan text could not be extracted."}'
    if parsed is None:
        return '{"error":"Plan text could not be extracted."}'
    page_count = min(plan.pages, parsed["page_count"])
    text_pages = [page for page in parsed["pages"] if page["page"] <= page_count]
    last_page = text_pages[-1]["page"] if text_pages else start_page - 1
    return json.dumps({
        "plan_id": str(plan.pk), "name": plan.name, "pages": text_pages,
        "next_page": last_page + 1 if last_page < page_count else None,
        "note": "Only embedded text was extracted. Drawings and image-only pages require visual review."
                if not any(page["text"].strip() for page in text_pages) else
                "Embedded PDF text only; drawing geometry was not interpreted.",
    }, ensure_ascii=False)
