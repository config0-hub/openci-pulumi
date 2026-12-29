# Regenerate openci-pulumi agent guidance

The generated files and Codex link are tracked. Only regeneration needs the
llm-config-setup kit. Edit the shared root page or skill under `layers/` here.
Set `KIT` to the kit checkout and run this in Bash from the openci-pulumi root
with Python 3.10+ and PyYAML. No global registration or `just update` is needed.

```bash
(
  set -eu
  for recipe in agents-md/root claude-md/root skills/openci-pulumi-pipeline; do
    PYTHONDONTWRITEBYTECODE=1 "$KIT/tools/harness.py" compose --shared-llm "$PWD/.shared-llm" \
      --target "$PWD" "$PWD/.shared-llm/this_repo/compose/$recipe.yaml"
  done
  cmp AGENTS.md CLAUDE.md
  test .agents/skills/openci-pulumi-pipeline/SKILL.md -ef .claude/skills/openci-pulumi-pipeline/SKILL.md
)
```
