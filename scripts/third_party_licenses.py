"""Print the licences of everything that a release contains besides HushCore's own code.

Needs Python 3.12, cargo and frontend/node_modules.
"""
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TARGETS = ("x86_64-pc-windows-msvc", "x86_64-unknown-linux-gnu", "aarch64-apple-darwin", "x86_64-apple-darwin")
LICENCE_FILES = ("licen[cs]e*", "copying*", "notice*", "unlicense*")


def linked_crates(target):
    """The crates that end up in the engine, without those only used to build or test it."""
    metadata = json.loads(subprocess.run(
        ["cargo", "metadata", "--format-version", "1", "--locked", "--filter-platform", target,
         "--manifest-path", str(ROOT / "engine" / "Cargo.toml")],
        check=True, capture_output=True).stdout)
    nodes = {node["id"]: node for node in metadata["resolve"]["nodes"]}
    root = metadata["resolve"]["root"]
    found, todo = set(), [root]
    while todo:
        crate = todo.pop()
        if crate not in found:
            found.add(crate)
            todo += [dep["pkg"] for dep in nodes[crate]["deps"] if any(kind["kind"] is None for kind in dep["dep_kinds"])]
    return {f"{p['name']} {p['version']}": p for p in metadata["packages"] if p["id"] in found - {root}}


def licence_texts(folder):
    files = {f for pattern in LICENCE_FILES for f in folder.glob(pattern, case_sensitive=False) if f.is_file()}
    return [f.read_text(encoding="utf-8", errors="replace").strip() for f in sorted(files)]


crates = {name: crate for target in TARGETS for name, crate in linked_crates(target).items()}
folders = {
    "DeepFilterNet 3, the network of HQ AI": ROOT / "engine" / "models" / "deepfilternet3",
    "Archivo, the font of the dashboard": ROOT / "frontend" / "node_modules" / "@fontsource-variable" / "archivo",
    **{name: Path(crates[name]["manifest_path"]).parent for name in sorted(crates)},
}
users, without_file = {}, []
for name, folder in folders.items():
    texts = licence_texts(folder)
    for text in texts:
        users.setdefault(text, []).append(name)
    if not texts:
        if name not in crates:
            sys.exit(f"No licence found for {name} in {folder}")
        without_file.append(name)

sys.stdout.reconfigure(encoding="utf-8", newline="\n")
print("HushCore contains the following software and data by others. Each licence text stands below its users.")
if without_file:
    print("\nThese packages name their licence without including its text:\n")
    for name in without_file:
        crate = crates[name]
        print(f"- {name}: {crate['license']}; {', '.join(a.split(' <')[0] for a in crate['authors']) or 'no authors named'}; {crate['repository'] or ''}")
for text, names in users.items():
    print("\n" + "=" * 80, "\n".join(names), "=" * 80, "", text, sep="\n")
