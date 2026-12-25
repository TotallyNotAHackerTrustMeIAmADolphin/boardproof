# Keep an agent from editing KiCad files as text

For a board project that uses Boardproof, not for this repository (its tests create KiCad files). Why a text edit is
dangerous: hard rule 1 in [CLAUDE.md](../../CLAUDE.md).

## 1. Settings block

Put this into `.claude/settings.json` in the folder where Claude Code is started for the project, or add the lines to
the `deny` list that is there:

```json
{
  "permissions": {
    "deny": [
      "Edit(*.kicad_sch)",
      "Edit(*.kicad_pcb)",
      "Edit(*.kicad_sym)",
      "Edit(*.kicad_mod)",
      "Edit(*.kicad_pro)",
      "Edit(*.kicad_dru)"
    ]
  }
}
```

An `Edit` rule covers every built-in tool that edits files; a `Write(...)` rule with a path matches nothing. A name
without a slash matches at any depth below the folder the session started in (and, by the documentation, below each
additional directory), nowhere else. Source:
[Claude Code permissions](https://code.claude.com/docs/en/permissions), read 2026-12-25.

**Tried once** (2026-12-25, Claude Code 2.1.358 on Linux, `acceptEdits` mode, this block):

| Attempt | Result |
|---|---|
| Edit tool on a `.kicad_pcb` | refused |
| Write tool, new `.kicad_sch`; new `.kicad_mod` in a subfolder | refused |
| `sed -i` on a `.kicad_dru`; on a `.kicad_sym` in a subfolder | refused |
| `echo x >>` onto a `.kicad_pro` in a subfolder | refused |
| Write tool on a `.txt` | written |
| `project_create` of Boardproof (three KiCad files) | written |
| `python3 -c "open(...,'a').write(...)"` on a `.kicad_mod` | **written: the block does not stop it** |

Not tried: the NotebookEdit tool (it edits notebooks), PowerShell, Windows, macOS, other permission modes.

## 2. Text for the project's own CLAUDE.md

```markdown
Change `.kicad_sch`, `.kicad_pcb`, `.kicad_sym`, `.kicad_mod`, `.kicad_pro` and `.kicad_dru` files only through the
Boardproof tools, never as text and never with a script. If no tool does what is needed: stop, leave the file as it
is, and report which tool is missing.
```

## What the block does not stop

- **A script or program that opens the file itself** (Python, Node, a build step). The rules see the text of a command,
  not what the program does.
- **The stronger way is the sandbox for shell commands** (`/sandbox`; Linux, macOS and WSL2) with the board files
  denied for writing: the operating system then refuses the write, also from a script. By default the sandbox lets
  commands write in the start folder. Local MCP servers such as Boardproof run outside it, so the tools still write.
  Two points from its documentation: on Linux and WSL2 a wildcard such as `*.kicad_pcb` in an `Edit` rule has no effect
  on sandboxed commands, so list each file, or a folder that holds only board files, in `sandbox.filesystem.denyWrite`;
  and a command may be run again outside the sandbox unless `sandbox.allowUnsandboxedCommands` is `false`. Source:
  [Bash sandboxing](https://code.claude.com/docs/en/sandboxing) and the
  [settings reference](https://code.claude.com/docs/en/settings-reference).
- **The sandbox was not tried here.** Its effect on git commands that rewrite board files (`git checkout`,
  `git restore`, `git stash`, a merge) is untested too; expect them to fail on a file that may not be written.

## The notice behind it

Boardproof remembers the hash of each KiCad file it writes. `verify_board` and the writing tools name a file that is
different now, under the key "changed_outside", with the time of Boardproof's last write. It changes no verdict and refuses
nothing: a normal save in KiCad looks the same. A file without a record is listed by `verify_board` under "no_record":
nothing is known about it. Details: decision 16 in [docs/ARCHITECTURE.md](../ARCHITECTURE.md).
