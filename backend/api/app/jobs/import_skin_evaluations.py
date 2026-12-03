"""Publish existing aggregate reports to the selected MLflow tracking store."""

import argparse
from pathlib import Path

from pydantic import TypeAdapter

from app.schemas.admin import SkinEvaluation
from app.services.skin_evaluation_service import publish_evaluation


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tracking-uri", required=True)
    parser.add_argument("archive", type=Path)
    args = parser.parse_args()
    models = TypeAdapter(list[SkinEvaluation]).validate_json(args.archive.read_bytes())
    if not models or len({model.version for model in models}) != len(models):
        parser.error("Expected one evaluation per model version")
    for model in models:
        run_id = publish_evaluation(args.tracking_uri, model)
        print(f"{model.version} {run_id}")


if __name__ == "__main__":
    main()
