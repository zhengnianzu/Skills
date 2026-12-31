"""List registered item versions and locally fetched pipeline pins without loading item code."""
import argparse
import json
from pathlib import Path

import yaml

from validate_changes import DEFAULT_ROOT, canonical


def inspect(root, terms):
    items = json.loads((root / "qa_item/metadata.json").read_text(encoding="utf-8"))["items"]
    for key, item in items.items():
        if terms and not any(term in (key + canonical(item)).casefold() for term in terms):
            continue
        latest = item["latest_version"]
        yield {"id": key, "name": item["name"], "versions": sorted(item["versions"]),
               "latest_version": latest, "spec": item["versions"][latest]}
    for file in sorted((root / "qa_pipeline").glob("*/*.yaml")):
        pipeline = yaml.safe_load(file.read_text(encoding="utf-8"))
        if not terms or any(term in canonical(pipeline).casefold() for term in terms):
            yield {"file": file.relative_to(root).as_posix(), "items": pipeline["items"]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(DEFAULT_ROOT))
    parser.add_argument("terms", nargs="*", help="任一 ID、名称、规则或关键词")
    args = parser.parse_args()
    for entry in inspect(args.root, [term.casefold() for term in args.terms]):
        print(canonical(entry))
