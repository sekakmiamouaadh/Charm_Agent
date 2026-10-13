"""Stop oversized plan uploads before Django buffers them to memory or disk."""
import re

from django.core.files.uploadhandler import FileUploadHandler, StopUpload
from django.http import JsonResponse


class PlanUploadLimit(FileUploadHandler):
    def __init__(self, request):
        super().__init__(request)
        self.file_bytes = 0
        self.files = 0

    def new_file(self, *args, **kwargs):
        super().new_file(*args, **kwargs)
        self.file_bytes = 0
        self.files += 1
        if self.files > 3:
            self.request.charm_upload_rejected = True
            raise StopUpload(connection_reset=True)

    def receive_data_chunk(self, raw_data, start):
        self.file_bytes += len(raw_data)
        if self.file_bytes > 10 * 1024 * 1024:
            self.request.charm_upload_rejected = True
            raise StopUpload(connection_reset=True)
        return raw_data

    def file_complete(self, file_size):
        return None


class CharmUploadLimitMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.method == "POST" and re.match(r"^/(?:ar/)?design-preview/charm/", request.path):
            try:
                too_large = int(request.META.get("CONTENT_LENGTH") or 0) > 32 * 1024 * 1024
            except ValueError:
                too_large = True
            if too_large:
                response = JsonResponse({"error": "Upload up to 3 PDFs, each no larger than 10 MB."}, status=413)
                response["Cache-Control"] = "private, no-store"
                response["X-Robots-Tag"] = "noindex, nofollow"
                return response
            request.upload_handlers.insert(0, PlanUploadLimit(request))
        return self.get_response(request)
