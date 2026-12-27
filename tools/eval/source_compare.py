"""Measure local message ranking against existing links. Never print any text or identifiers."""

from pathlib import Path
import argparse
from collections import Counter
from contextlib import closing
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from wxbot_studio.core.config import load_config
from wxbot_studio.curator import source_review as sr, manifest
from wxbot_studio.curator.inventory import Inventory
from wxbot_studio.curator.manual import Manual
from wxbot_studio.storage import db


def compare(service, account, room, index_path):
    tally = Counter()
    with closing(db.connect(service.world_path, readonly=True)) as world:
        world.execute("BEGIN")
        inv = Inventory(world, manifest.authorize(world, account, room))
        for oid in sorted(inv.direct):
            item = inv.item(oid)
            if not item["local"] or item["kind"] not in sr.evidence_tools.SEARCHABLE:
                continue
            tally["direct"] += 1
            allowed = world.execute(
                sr.BASE + " AND EXISTS (SELECT 1 FROM object_sources os WHERE "
                "os.object_id=:oid AND os.msg_uid=m.msg_uid) LIMIT 1",
                dict(room=room, oid=oid, cutoff=int(time.time() * 1000)),
            ).fetchone()
            if not allowed:
                continue
            tally["eligible"] += 1
            found = set()
            for method in ("literal", "terms", "origin"):
                # Ranking uses only current entry metadata and text. The linked flag is computed afterwards.
                result = sr.lookup(
                    inv, service.tz, dict(object=oid, match=method), index_path
                )
                if result["items"]:
                    tally[method + "_any"] += 1
                rank = next(
                    (i for i, c in enumerate(result["items"], 1) if c["linked"]), 0
                )
                if not rank:
                    continue
                found.add(method)
                for k in (1, 3, 10):
                    tally[f"{method}_top{k}"] += int(rank <= k)
            if found & {"literal", "terms"}:
                tally["literal_or_terms_top10"] += 1
            if found:
                tally["any_top10"] += 1
            if len(found) == 1:
                tally["only_" + next(iter(found))] += 1
    return dict(sorted(tally.items()))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--account", type=int, required=True)
    parser.add_argument("--group", type=int, required=True)
    parser.add_argument("--index-db", type=Path)
    args = parser.parse_args()
    svc = Manual(load_config())
    print(compare(svc, args.account, args.group, args.index_db or svc.index_path))
