import json
import sys
from pathlib import Path

BE_ROOT = Path(__file__).resolve().parents[2]
if str(BE_ROOT) not in sys.path:
    sys.path.insert(0, str(BE_ROOT))

from app.main import app


def main():
    out_path = BE_ROOT / "artifacts" / "audit" / "openapi.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    openapi_schema = app.openapi()
    out_path.write_text(
        json.dumps(openapi_schema, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    print(f"Exported OpenAPI schema to {out_path}")


if __name__ == "__main__":
    main()
