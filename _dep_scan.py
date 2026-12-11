"""Scan transitive import closure of test-imported modules; flag 3rd-party imports."""
import ast, sys
from pathlib import Path

ROOT = Path("it-lead-mcp-server")
PKG = ROOT / "it_lead_mcp_server"

SEEDS = [
    "handlers.human_interface_handlers",
    "utils.artifact_notify", "utils.artifact_publish", "utils.env_requirements",
    "utils.opencode_run", "utils.product_deploy", "utils.products",
    "utils.self_fix", "utils.stale_base", "utils.task_assignment",
    "utils.task_lifecycle",
]

STDLIB = set(sys.stdlib_module_names)
THIRD_PARTY_OK = {"requests"}  # installed in QA venv

def module_path(rel):
    return PKG / (rel.replace(".", "/") + ".py")

def top_imports(pyfile):
    tree = ast.parse(pyfile.read_text())
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                out.append(a.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                out.append(node.module.split(".")[0])
            elif node.level > 0:
                # relative: level=1 -> file's dir; level=N -> N-1 dirs up
                parts = list(pyfile.relative_to(PKG).with_suffix("").parts[:-1])
                for _ in range(node.level - 1):
                    if parts:
                        parts.pop()
                if node.module:
                    out.append("PKGREL:" + ".".join(parts + node.module.split(".")))
    return out

visited = set()
queue = list(SEEDS)
tp_hits = {}
while queue:
    mod = queue.pop()
    if mod in visited:
        continue
    visited.add(mod)
    p = module_path(mod)
    if not p.exists():
        print(f"MISSING FILE: {mod} -> {p}")
        continue
    for imp in top_imports(p):
        if imp.startswith("PKGREL:"):
            rel = imp[7:]
            if (PKG / (rel.replace(".", "/") + ".py")).exists():
                queue.append(rel)
        elif imp == "it_lead_mcp_server":
            continue  # package root (lazy now)
        elif imp not in STDLIB:
            tp_hits.setdefault(imp, set()).add(mod)

print("=== transitive package modules visited:", len(visited))
print("=== third-party (non-stdlib) imports found:")
for mod, users in sorted(tp_hits.items()):
    tag = "OK(qa)" if mod in THIRD_PARTY_OK else "MISSING-IN-QA"
    print(f"  {mod:20s} [{tag}] <- {sorted(users)}")