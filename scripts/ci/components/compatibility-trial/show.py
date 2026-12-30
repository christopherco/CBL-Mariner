# Temporary. Writes the report about one architecture, as for a pull request.
import json
import sys
from pathlib import Path

sys.path.insert(0, "scripts/ci/components/compatibility")
sys.path.insert(0, "scripts/ci/components")
import report
import verdict

verdict.ARCHITECTURES = report.ARCHITECTURES = ("x86_64",)
result = verdict.decide(json.loads(Path("replay/plan.json").read_text()), Path("replay/comparisons"))
print(json.dumps({key: result[key] for key in ("result", "reason", "findings", "existing", "notes")}, indent=1), file=sys.stderr)
print(report.write(result, "https://github.com", "https://github.com"))