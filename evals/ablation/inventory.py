"""Inventory of agent-facing text: bytes per file and per claim class.

Classes: R restates code/types (delete) | E mechanically enforceable | J irreducible judgment | H human walkthrough/example.
Line-range labels for the READMEs come from six independent classifier runs (cited code symbols were spot-checked, see REPORT.md);
SKILL.md rows are labelled per sentence. Usage: python inventory.py [repo_root]
"""
from __future__ import annotations

import re
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
PKG = ".agents/skills/"


def spans(text):
    out = {}
    for item in text.split(","):
        item = item.strip()
        a, cls = item.split(":")
        lo, _, hi = a.partition("-")
        out[(int(lo), int(hi or lo))] = cls
    return out


ROOT_README = spans("""1-3:R,4-5:R,6-8:R,9-10:E,11-16:R,17-29:R,30-36:R,37-38:R,39-42:R,43-44:R,45-46:R,47-50:R,51-52:R,53-88:E,89:J,90-93:R,94-97:R,98-110:E,
111-113:R,114-116:J,117-120:J,121-166:R,167-174:H,175-181:R,182-183:J,184-200:R,201-206:E,207-211:R,212-213:E,214-232:R,233-247:E,248-251:R,252-265:H,
266-286:R,287-299:E,300-303:R,304-305:J,306-308:R,309-318:H,319-329:R,330-334:J,335-342:H,343:E,344-346:J,347-350:R,351-357:H,358-359:R,360-362:J,
363-374:R,375-376:J,377-392:R,393:J,394-399:R,400-410:H,411-418:R,419-420:E,421-424:R,425-428:J,429-430:R,431-439:E,440-443:R,444-445:R,446-447:R,
448-449:R,450-451:R,452-453:R,454-455:R,456-459:R,460-461:R,462-463:R,464:R,465:R,466:R,467:R,468:R,469:R,470-471:R,472-474:R,475:R,476:R,477-478:R,
479-482:R,483-499:E,500-501:R,502-503:R,504-505:R,506-507:E,508-516:H,517-518:R,519-520:R,521-522:R,523-524:R,525-526:R,527-528:R,529:H,530-531:R,
532-533:R,534-545:R,546-548:R,549-550:R,551-552:R,553-554:R,555-556:R,557-568:R,569-570:E,571-576:R,577-580:R,581-582:J,583-584:R,585-588:R,589-590:E,
591-592:R,593-598:R,599-600:R,601-604:R,605-608:R,609-612:R,613-616:R,617-622:R,623-624:E,625-628:R,629-632:R,633-636:R,637-643:H,644-645:R""")
ORCA_README = spans("1-4:J,5-8:R,9-32:H,33-40:R,41-45:J,46-66:R,67-73:R,74-78:R,79-91:R,92-101:R,102-114:R,115-118:R,119:R,120-130:R,131-136:R,137-145:R")
# Sentence classes in document order (sentences split on the full stop 。 ; front matter excluded).
SKILL = {
    "orca-team-workflow": "J R R R R J J | R J E J E | J R R | J R R R J | R R R R R | R R R | R J R E",
    "multica-team-workflow": "J R R R R J J J | R J R E J E | J R J R R | J R R R J | R R R R R R R | R J R E",
}


def inventory():
    rows = []
    for path in sorted((ROOT / ".agents/skills").glob("*/SKILL.md")) + sorted((ROOT / ".agents/skills").glob("*/README.md")) + [ROOT / "README.md"] + sorted(ROOT.glob("AGENTS.md")):
        rel = path.relative_to(ROOT).as_posix()
        data = path.read_bytes()
        text = data.decode("utf8").replace("\r\n", "\n")
        counts: Counter = Counter()
        if path.name == "SKILL.md":
            body = text.split("---", 2)[2]
            key = path.parent.name
            if key in SKILL and path.stat().st_size > 1000:
                paragraphs = [p for p in body.strip().split("\n\n")]
                labels = [x.split() for x in SKILL[key].split("|")]
                for para, lab in zip(paragraphs, labels):
                    sentences = [s for s in re.split(r"(?<=。)", para) if s.strip()]
                    for i, sentence in enumerate(sentences):
                        counts[lab[min(i, len(lab) - 1)]] += len(sentence.encode("utf8"))
            else:
                counts["kept"] += len(body.encode("utf8"))
            counts["J"] += 0
        else:
            table = ROOT_README if path.parent == ROOT else ORCA_README if "orca" in rel else None
            if table is None or path.name == "AGENTS.md" or len(data) < 1000:
                counts["kept"] += len(data)
            else:
                lines = data.decode("utf8").splitlines(keepends=True)
                for (lo, hi), cls in table.items():
                    counts[cls] += sum(len(l.encode("utf8")) for l in lines[lo - 1:hi])
        rows.append((rel, len(data), counts))
    return rows


if __name__ == "__main__":
    print("| file | bytes | R delete | E enforce | J judgment | H walkthrough | kept/unlabelled |\n|---|---:|---:|---:|---:|---:|---:|")
    for rel, size, c in inventory():
        print(f"| {rel} | {size} | {c['R']} | {c['E']} | {c['J']} | {c['H']} | {c['kept']} |")
    tmpl = sorted((ROOT / ".agents/skills").glob("*/templates/*.tmpl"))
    print(f"\nrole templates (product payload, not pruned): {len(tmpl)} files, {sum(t.stat().st_size for t in tmpl)} bytes")
