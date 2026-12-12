"""Rebuild bundled notices from the pinned, installed frontend packages."""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FRONTEND = ROOT / "frontend"


def render():
    packages = json.loads((FRONTEND / "package-lock.json").read_bytes())["packages"]
    parts = [
        "# Third-party notices",
        "The following notices apply to the respective third-party components only. "
        "They do not grant a license to AgentBridge Workbench itself.",
        "The Windows portable package also includes the unmodified CPython embeddable "
        "distribution. Its license and third-party notices are in `runtime/LICENSE.txt`.",
        "## Frontend dependencies and build helpers",
        "These texts come from the installed packages pinned in `frontend/package-lock.json`. "
        "The list includes the production dependency tree, its type packages, and Vite "
        "for the runtime helpers in the built frontend.",
    ]
    for path, spec in sorted(packages.items()):
        if not path or spec.get("dev") and path != "node_modules/vite":
            continue
        folder = (FRONTEND / path).resolve()
        if not folder.is_relative_to((FRONTEND / "node_modules").resolve()):
            raise ValueError(f"Unexpected dependency path: {path}")
        meta = json.loads((folder / "package.json").read_bytes())
        if meta["version"] != spec["version"] or meta["name"] != path.split("node_modules/")[-1]:
            raise ValueError(f"Installed package differs from lockfile: {path}. Run npm ci first.")
        texts = sorted(p for p in folder.iterdir() if p.is_file() and
                       p.name.lower().startswith(("license", "licence", "copying", "notice")))
        if not texts:
            raise ValueError(f"Missing license text for {path}")
        parts.append(f"### {meta['name']} {spec['version']}")
        for item in texts:
            content = item.read_text(encoding="utf-8-sig").strip()
            if not content:
                raise ValueError(f"Empty notice for {path}")
            parts.append(f"{item.name}\n\n" + "\n".join(("    " + line).rstrip() for line in content.splitlines()))
    return "\n\n".join(parts) + "\n"


if __name__ == "__main__":
    target = ROOT / "THIRD_PARTY_NOTICES.md"
    notices = render()
    target.write_text(notices, encoding="utf-8", newline="\n")
    print(f"{target.name}: {notices.count(chr(10) + '### ')} packages")
