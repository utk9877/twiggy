"""Copy evals/results/latest.md into README.md between the EVALS markers."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
md = (ROOT / "evals" / "results" / "latest.md").read_text().split("\n", 1)[1].strip()  # drop the H1
readme = (ROOT / "README.md").read_text()
readme = re.sub(r"<!-- EVALS:START -->.*<!-- EVALS:END -->",
                lambda _: f"<!-- EVALS:START -->\n{md}\n<!-- EVALS:END -->", readme, flags=re.S)
(ROOT / "README.md").write_text(readme)
print("README updated")
