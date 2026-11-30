<!-- espalier:begin (written by Espalier; edit outside this block) -->
## Espalier: how to work in this project

This project is built from designs in `design/` (Mermaid flows with rules). The designs are the
source of truth; the Espalier compiler verifies the code against them and nothing is recorded without the
user's approval.

- **Your brief**: `.espalier/build/brief.md` when building, `.espalier/plan/brief.md` when
  planning. Follow it; it says which `@node(...)` goes on which function and which rules need definitions.
- **Never edit the user's own designs** (`design/*.mmd`). While planning, write only inner layers
  (`design/<flow>/<box>.mmd`) and decisions; no code. If a design looks wrong, say so instead.
- **Record lower-level choices as decisions**, never as *stated*: only the user states things. Use the
  `esp_record_decision` tool, or write `%% decision <step>: <topic> = <choice> (filled|assumed|open)`.
- **Compile before you finish**: call the `esp_compile` tool (or run `esp compile`) and fix every problem.
- Tools from the `espalier` MCP server: `esp_brief`, `esp_compile`, `esp_explain`, `esp_questions`,
  `esp_record_decision`.
<!-- espalier:end -->
