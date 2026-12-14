# Orchestra Private Overlay Template (`ORCHESTRA_OVERLAY_DIR`)

This directory is a synthetic open-source template showing how to layer private operator
rules, project catalogs, knowledge bases, pipelines, security stop-lists, and declarative
UI widgets on top of the public Orchestra core without editing tracked core files.

## Quick Start

1. Copy this directory to a private location outside the public repository (for example,
   `/etc/orchestra/overlay` or a separate private git repository).
2. Update `overlay.yaml` and `projects.yaml` with your local project scopes.
3. Export the overlay directory in the Orchestra service environment:

   ```sh
   export ORCHESTRA_OVERLAY_DIR=/path/to/your/private-overlay
   ```

When `ORCHESTRA_OVERLAY_DIR` is unset or empty, Orchestra runs autonomously on its public
defaults. If the overlay manifest is corrupt, uses an unsupported `overlay_schema_version`,
or contains path traversal / symlink escapes, Orchestra logs a structured error and falls
back cleanly to the last-known-good snapshot (or public defaults) without crashing startup.

## Directory Layout

```text
overlay/
├── overlay.yaml                         # Required manifest (overlay_schema_version: 1)
├── projects.yaml                        # Optional project catalog override
├── temp-rules.yaml                      # Optional global temporary rules override
├── global/
│   ├── rules.d/*.md                     # Cross-project operator rules (sorted by name)
│   ├── prompts.d/*.md                   # Cross-project prompt snippets (sorted by name)
│   └── kb.d/                            # Cross-project KB index (README.md + topics)
├── projects/
│   └── example-app/
│       ├── project.yaml                 # Optional explicit scope declaration
│       ├── rules.d/*.md                 # Rules strictly isolated to example-app
│       ├── prompts.d/*.md               # Prompt snippets strictly isolated to example-app
│       └── kb.d/                        # KB strictly isolated to example-app
├── $ORCHESTRA_OVERLAY_DIR/pipelines/    # Optional overlay pipelines layered over default
├── ui/
│   └── widgets.json                     # Declarative UI widgets (allowlisted types only)
└── security/
    └── public-forbidden-strings.txt     # Local stop-list for secret/publish guard
```

## Isolation Guarantees

- **Strict per-scope isolation:** `projects/<id>/{rules.d,prompts.d,kb.d}` is injected
  only when an agent's canonical `scope` matches that project's exact declared scope.
- **Public-core coding worker isolation:** Ordinary coding workers operating on the public
  Orchestra core repository (or its worktrees) never receive private overlay `rules.d`,
  `prompts.d`, or `kb.d`, preventing accidental leaks of private operational context into
  public commits. Orchestrators and explicit `allow_overlay_context=True` ops workers
  receive their properly scoped overlay context.
- **Declarative-only UI widgets:** `GET /api/overlay/widgets` is owner-authenticated and
  validates strict allowlisted widget types (`metric_badge`, `link_chip`, `status_pill`,
  `quota_slot`), rejecting arbitrary HTML, scripts, event handlers, or unsafe URLs.
