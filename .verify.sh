#!/bin/bash
# Full acceptance verifier for task-1796980251648 (rework: coder variant policy).
cd "$(dirname "$0")" || exit 1
PY=python3

echo "### /tmp free space at start"
df -m /tmp | tail -1
ls -1 /tmp/oc-builds | sort > "$PWD/.ocb-before.txt"

echo "### it-lead alone"
$PY -m pytest it-lead-mcp-server/tests -q 2>&1 | tail -3
echo "### vibe alone"
$PY -m pytest mcp-std-coder/mcp-vibe-coding-agent/tests -q 2>&1 | tail -3

echo "### combined order A (it-lead then vibe)"
$PY -m pytest it-lead-mcp-server/tests mcp-std-coder/mcp-vibe-coding-agent/tests -q 2>&1 | tail -3
echo "### combined order B (vibe then it-lead)"
$PY -m pytest mcp-std-coder/mcp-vibe-coding-agent/tests it-lead-mcp-server/tests -q 2>&1 | tail -3

echo "### root pytest -q"
$PY -m pytest -q 2>&1 | tail -3

echo "### py_compile all .py"
$PY - <<'EOF'
import pathlib, sys
bad = []
files = [p for p in pathlib.Path('.').rglob('*.py')
         if '__pycache__' not in p.parts and '.qa_venv' not in p.parts and 'venv' not in p.parts]
for p in files:
    try:
        compile(p.read_text(encoding='utf-8'), str(p), 'exec')
    except SyntaxError as e:
        bad.append((p, e))
print("syntax-checked files:", len(files), "| failures:", len(bad))
for p, e in bad[:10]:
    print("FAIL", p, e)
sys.exit(1 if bad else 0)
EOF

echo "### /tmp/oc-builds residue check (dirs created by a test run)"
ls -1 /tmp/oc-builds | sort > "$PWD/.ocb-after.txt"
echo "new entries in /tmp/oc-builds during this run:"
comm -13 "$PWD/.ocb-before.txt" "$PWD/.ocb-after.txt" || true
for d in jobmode syncmode variant-first variant-rework; do
  [ -e "/tmp/oc-builds/$d" ] && echo "RESIDUE: $d" || true
done

echo "### agent copies in sync"
grep -n '^model:' opencode-agents/coder.md /root/.config/opencode/agents/coder.md

echo "### variant policy"
grep -n 'base_tree else' mcp-std-coder/mcp-vibe-coding-agent/dependencies/vibe_coder.py
grep -n 'model\["variant"\]\|model_obj\["variant"\]' mcp-std-coder/mcp-vibe-coding-agent/dependencies/opencode_run.py

echo "### vibe suite hermetic with /tmp/oc-builds read-only"
chmod 555 /tmp/oc-builds
$PY -m pytest mcp-std-coder/mcp-vibe-coding-agent/tests -q 2>&1 | tail -2
chmod 755 /tmp/oc-builds

echo "### README visual assets"
grep -n '## Visual assets' README.md
