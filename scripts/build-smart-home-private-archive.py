#!/usr/bin/env python3
"""Build the 0.1.2 Mac archive or an address-free cloud manifest example."""
import argparse
import io
import json
from pathlib import Path
import zipfile


SOURCE = Path(__file__).resolve().parents[1] / "plugins" / "artem-smart-home" / "desktop-0.1.2"
MEMBERS = ("plugin.json", "mcp.json", "server.py")


def example_manifests() -> dict[str, bytes]:
    manifest = json.loads((SOURCE / "plugin.json").read_bytes())
    manifest["version"] = "0.1.3"
    mcp = {
        "$schema": "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json",
        "mcpServers": {
            "artem-smart-home": {
                "type": "streamable-http",
                "url": "https://smart-home.example.invalid/cloud/mcp",
                "extensions": {"com.openai": {"auth": {
                    "type": "oauth", "client": {"mode": "dcr"}, "defaultScopes": ["read:user"],
                }}},
            },
        },
    }
    return {
        name: (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode()
        for name, value in (("plugin.json", manifest), ("mcp.json", mcp))
    }


def build_archive(variant: str) -> bytes:
    entries = example_manifests() if variant == "cloud-example" else {
        name: (SOURCE / name).read_bytes() for name in MEMBERS
    }
    target = io.BytesIO()
    with zipfile.ZipFile(target, "w") as archive:
        for name, data in entries.items():
            item = zipfile.ZipInfo(f"artem-smart-home/{name}", date_time=(1980, 1, 1, 0, 0, 0))
            item.create_system = 3
            item.compress_type = zipfile.ZIP_DEFLATED
            item.external_attr = 0o100644 << 16
            archive.writestr(item, data)
    return target.getvalue()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--variant", choices=("mac-0.1.2", "cloud-example"), required=True)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    if args.output.suffix.lower() != ".zip":
        parser.error("--output must be a ZIP filename")
    data = build_archive(args.variant)
    with args.output.open("xb") as stream:
        stream.write(data)


if __name__ == "__main__":
    main()
