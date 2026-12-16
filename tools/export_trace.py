"""Печатает трассу из Phoenix в JSON: python -m tools.export_trace <request_id>."""
import json
import sys
from datetime import datetime

import httpx

from app.config import settings

response = httpx.get(
    f"{settings.traces_url}/v1/projects/nimbus/spans", params={"trace_id": sys.argv[1], "limit": 1000}, timeout=20
)
response.raise_for_status()
spans = sorted(response.json()["data"], key=lambda span: span["start_time"])
if not spans:
    sys.exit("trace not found")
start = datetime.fromisoformat(spans[0]["start_time"])
names = {span["context"]["span_id"]: span["name"] for span in spans}
json.dump(
    {
        "trace_id": sys.argv[1],
        "spans": [
            {
                "name": span["name"],
                "parent": names.get(span["parent_id"]),
                "start_ms": round((datetime.fromisoformat(span["start_time"]) - start).total_seconds() * 1000, 1),
                "duration_ms": round(
                    (datetime.fromisoformat(span["end_time"]) - datetime.fromisoformat(span["start_time"])).total_seconds() * 1000, 1
                ),
                "status": span["status_code"],
                "status_message": span["status_message"],
                "attributes": span["attributes"],
            }
            for span in spans
        ],
    },
    sys.stdout,
    ensure_ascii=False,
    indent=1,
)
