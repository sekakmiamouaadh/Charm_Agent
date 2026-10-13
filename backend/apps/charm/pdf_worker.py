"""Small, resource-limited PDF parser subprocess. No Django settings or secrets."""
import json
import resource
import sys
from io import BytesIO

from pypdf import PdfReader


def main():
    resource.setrlimit(resource.RLIMIT_CPU, (3, 3))
    resource.setrlimit(resource.RLIMIT_AS, (512 * 1024 * 1024,) * 2)
    resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
    content = sys.stdin.buffer.read(10 * 1024 * 1024 + 1)
    if len(content) > 10 * 1024 * 1024 or not content.startswith(b"%PDF-"):
        return 1
    reader = PdfReader(BytesIO(content), strict=True)
    if reader.is_encrypted:
        return 1
    pages = len(reader.pages)
    if not 1 <= pages <= 50:
        return 1
    if sys.argv[1] == "validate":
        result = {"ok": True, "page_count": pages}
    elif sys.argv[1] == "extract":
        start = int(sys.argv[2])
        if not 1 <= start <= pages:
            return 1
        result = {"ok": True, "page_count": pages, "pages": [
            {"page": page_no, "text": (reader.pages[page_no - 1].extract_text() or "")[:3000]}
            for page_no in range(start, min(start + 2, pages + 1))
        ]}
    else:
        return 1
    sys.stdout.write(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (Exception, MemoryError):
        sys.exit(1)
