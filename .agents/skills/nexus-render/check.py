"""Local Nexus Render checks. No package installation or remote services."""
import argparse
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[3]
SKILLS = (
    "graphify", "systematic-debugging", "data-visualization",
    "geospatial-and-cartographic-visualization",
    "gsap", "hyperframes", "remotion-best-practices",
)
SOURCES = (
    "hyperframes_stage.py",
    "hyperframes/geo_map.py",
    "hyperframes/infographic.py",
    "hyperframes/motion.py",
    "hyperframes/evidence.py",
    "hyperframes/clip.py",
)
TESTS = {
    "map": "tests/test_nexus_map.py",
    "infographic": "tests/test_nexus_infographic.py",
    "recipe": "tests/test_hyperframes_stage.py",
}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task", choices=["status", "graph", *TESTS, *SKILLS])
    task = parser.parse_args().task
    if task in SKILLS:
        skill = Path.home() / ".agents" / "skills" / task / "SKILL.md"
        if not skill.is_file():
            parser.error(f"Missing local skill: {task}")
        print(skill.read_text(encoding="utf-8"))
        return 0
    if task == "status":
        missing = False
        for name in SKILLS:
            path = Path.home() / ".agents" / "skills" / name / "SKILL.md"
            present = path.is_file()
            print(name, path if present else "MISSING")
            missing |= not present
        return int(missing)
    if task == "graph":
        if not shutil.which("graphify"):
            parser.error("Graphify CLI unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            for source in SOURCES:
                path = (ROOT / source).resolve()
                if not path.is_relative_to(ROOT):
                    parser.error("Source outside repository")
                target = Path(tmp) / source
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, target)
            result = subprocess.run(["graphify", "update", "."], cwd=tmp)
            report = Path(tmp) / "graphify-out" / "GRAPH_REPORT.md"
            if result.returncode or not report.is_file():
                return result.returncode or 1
            print(report.read_text(encoding="utf-8"))
        return 0
    test = TESTS[task]
    if not (ROOT / test).is_file():
        parser.error("Test unavailable: " + test)
    command = [sys.executable, "-B", "-m", "unittest", "discover",
               "-s", "tests", "-p", Path(test).name, "-v"]
    return subprocess.run(command, cwd=ROOT).returncode


if __name__ == "__main__":
    sys.exit(main())
