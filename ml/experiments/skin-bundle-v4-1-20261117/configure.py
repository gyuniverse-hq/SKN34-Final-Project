"""Create local input configs for a fresh v4.1 experiment."""

import argparse
import json
from pathlib import Path

ML = Path(__file__).resolve().parents[2]


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--smartphone-root", type=Path, required=True)
    p.add_argument("--acne-root", type=Path, required=True)
    args = p.parse_args()
    for path in (args.smartphone_root, args.acne_root):
        if not path.is_dir():
            raise NotADirectoryError(path)
    out = ML / "runs/v41-local-config"
    out.mkdir(parents=True, exist_ok=True)
    files = (out / "smartphone.toml", out / "acne.toml")
    if any(path.exists() for path in files):
        raise FileExistsError("Local configs exist; preserve or move them before creating new ones")

    def quote(value):
        return json.dumps(str(value), ensure_ascii=False)

    source = ML / "runs/pore-unsharp75-contrast40-20261028/manifest"
    files[0].write_text(
        "[data]\nroot = "
        + quote(args.smartphone_root.resolve())
        + "\noutput = "
        + quote(source.resolve())
        + "\nseed = 42\nfolds = 7\nvalid_fold = 1\ntest_fold = 0\n"
        + '\n[train]\noutput = "runs/v41-unused"\n',
        encoding="utf-8",
    )
    template = (ML / "configs/acne04_wce_sam.toml").read_text(encoding="utf-8")
    template = template.replace(
        'root = "data/Classification/Classification"', "root = " + quote(args.acne_root.resolve())
    )
    files[1].write_text(template, encoding="utf-8")
    print("\n".join(str(x) for x in files))


if __name__ == "__main__":
    main()
