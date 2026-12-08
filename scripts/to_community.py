"""Copy the package into a credibledata/community-apps checkout, for a release pull request.

The package there is this one's model and app plus its own README and catalogue card
(community/): publisher.json, wow.malloy, public/, community/README.md (as README.md),
community/community-card.json and community/card.svg. Everything else here (the pipeline,
the workflows, the scheduler) stays in this repository. The copy replaces the folder whole,
so a file removed here is removed there.

  python scripts/to_community.py ../credibledata/community-apps
"""

import argparse
import pathlib
import shutil

REPO = pathlib.Path(__file__).resolve().parent.parent
NAME = "wow-forever-market"
FILES = {"publisher.json": "publisher.json", "wow.malloy": "wow.malloy",
         "community/README.md": "README.md", "community/community-card.json": "community-card.json",
         "community/card.svg": "card.svg"}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("checkout", type=pathlib.Path, help="a credibledata/community-apps checkout")
    args = ap.parse_args()
    dest = args.checkout / "packages" / NAME
    if not (args.checkout / "packages").is_dir():
        raise SystemExit(f"{args.checkout} has no packages/ folder: not a community-apps checkout")
    shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True)
    for src, to in FILES.items():
        shutil.copyfile(REPO / src, dest / to)
    shutil.copytree(REPO / "public", dest / "public", ignore=shutil.ignore_patterns(".DS_Store"))
    size = sum(f.stat().st_size for f in dest.rglob("*") if f.is_file())
    count = sum(1 for f in dest.rglob("*") if f.is_file())
    print(f"{dest}: {count} files, {size / 1024:.0f} KiB (community-apps allows 20 MiB and 500 files)")


if __name__ == "__main__":
    main()
