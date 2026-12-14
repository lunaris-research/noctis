# Noctis Guide Style

How to write a module guide in `docs/guides/`. Every guide follows the same layout, so a reader who knows one guide can find their way around all of them.

## Who a guide is for

Someone who knows Python but is new to this module, and maybe new to trading and data science. After reading the guide they can use the module, change it safely and check that it still works. They shouldn't need to read the code first.

## One guide per module

- One file per package under `src/`: `docs/guides/<package>.md` (`risk.md` for `src/risk/`). A process with no package of its own gets a guide named for it (`fill_stream.md`).
- The title says what the module does, in plain words: `# How Noctis Decides Risk`. Add the source path when the name doesn't make it obvious: `` # Secrets and Environments (`src/credentials/`) ``.
- A guide changes in the same PR as its module. A guide that says something the code no longer does is a bug.

## The opening

Before section 1, in this order:

1. **One paragraph:** what the module does, what the guide covers, and where its examples come from ("Examples come from `tests/unit/test_labels_walk.py`").
2. **Words used here** (when the guide needs any): each term in bold with a one-line plain definition. Define every trading or data-science term the guide uses (signal, feature, label, bracket order), even ones another guide already defines: each guide is read on its own.
3. **Files:** a table of every file the module owns, plus the outside files it depends on (its SQL in `storage/`, its migrations, its settings), front door first.

| File | Job |
|---|---|
| `risk/__init__.py` | The front door. Other code imports only from `risk`. |
| `risk/manager.py` | `decide`: sizes a buy and runs the guardrails in priority order. |

Then a `---` line.

## The sections, in order

Every guide has these eight numbered sections, in this order, with these headings. A `---` line goes between sections.

| # | Heading | What it answers |
|---|---|---|
| 1 | The big picture | Where does the module sit, and what happens, step by step? |
| 2 | The front door | What can other code call, with what, and what comes back? |
| 3 | How it works | How does each step work, with real numbers? |
| 4 | Settings | Which settings change its behavior? |
| 5 | What it saves | Which rows, tables and views does it write or read? |
| 6 | When things go wrong | What happens on each failure, who is told, and what recovers it? |
| 7 | Known limits | What doesn't it handle yet, and what does that cost? |
| 8 | Checking it | Which tests and scripts prove it works? |

**A section with nothing to say keeps its heading** and one line saying why: "Nothing is saved: the stream writes through `fills`." The reader then knows it was thought about, and section numbers stay the same in every guide.

**How it works may take several sections.** A large module splits section 3 into 3a, 3b, ... (`## 3a. Sizing: how many shares`), each one step or idea. They all sit between the front door and the settings.

### 1. The big picture

- Opens with a diagram (see "Diagrams" below): the module's steps in order, what goes in and what comes out, and which module calls it.
- Then the few rules the reader must never forget, in bold: "**Nothing lives in memory between cycles.**"
- Ends with what happens if the whole module fails in one sentence; the details go in section 6.

### 2. The front door

- What `__init__.py` exports, as a table: name, what it does, who calls it.
- One example call with its inputs and what comes back.
- Anything a caller must do first or must never do ("call `configure` once at startup", "never import from `risk.manager`").

### 3. How it works

- One step at a time, in the order the code runs them.
- Real examples: real settings, numbers taken from the tests, a before/after table where a step changes data.
- The reason behind each design choice, next to the choice, in one or two sentences ("**Why a second check:** the stream can miss a fill while it reconnects."). Design reasons live here, not in code comments.
- Background a beginner needs (what a candle is, why SIP volume) goes here too, right before the step that needs it.

### 4. Settings

A table: the setting, its value, what it changes, where it's set.

| Setting | Value | What it changes | Where |
|---|---|---|---|
| `KILL_SWITCH_FRACTION` | `0.05` | The account's daily loss that stops every buy | `config/constants.py` |

Name the settings file setting (`TRADING_MODE`) or the constant, never a number on its own. Say what one setting change reconfigures elsewhere.

### 5. What it saves

- Every table it writes, with the columns that matter and who else reads them; every view built on them.
- Whether rows are append-only, and which columns the bot may never change.
- Example queries are welcome here (one question each, the SQL, what the answer means).

### 6. When things go wrong

A table: the failure, what the module does, the alert (channel, and once on start or every time), and what ends it.

| Failure | What happens | Alert | Ends when |
|---|---|---|---|
| The risk snapshot can't be built | No buys this cycle; exits and sells still run | Once when it starts, once when it recovers | A cycle builds the snapshot again |

Cover one bad item in a batch, an outage, a restart in the middle, and bad outside data.

### 7. Known limits

One bullet per limit: what it is, what it costs today, and what would fix it. A limit that's fixed is deleted, not struck through.

### 8. Checking it

The test files that cover the module (contract tests first) and any paper check script, one bullet each, with what it proves. Say who may run a script ("the owner runs it").

## Writing

- **Plain words, short sentences.** One idea per sentence. Say "the bot sells" rather than "a sell is executed".
- **Start each section with its point** in one sentence, then the detail.
- **Present tense, no history.** Say what the code does now. No dates, no "used to", no "now", no "new", no "was changed": history lives in git.
- **No plan references.** No task, decision, phase, step or review numbers from the plan: name the thing. A guide may number the steps of its own procedure ("Step 1: read it"). `tests/unit/test_no_plan_references.py` checks every file under `docs/` except `docs/personal/`.
- **Names in backticks:** functions (`close_position`), files from `src/` (`risk/manager.py`), settings (`MAX_LEVERAGE`), tables and columns (`orders.status`), values (`shadow`).
- **Links to other guides** by path and section: `docs/guides/engine.md` section 6. Explain the other module in one sentence instead of making the reader jump.
- **Bold** for the rule a reader must remember, sparingly: one or two per section.
- **One paragraph per line** in the file; no hard wrapping.

## Diagrams

- Plain text in a fenced code block, so they read the same in an editor, on GitHub and in a terminal.
- At most 120 characters wide.
- Boxes with `┌─┐ │ └─┘`, arrows with `→`, `↓` or `──▶`; numbered steps down the left; a short note on the right of a step.
- One idea per diagram: the flow, a timeline, or a before/after. Two small diagrams beat one crowded one.
- Every diagram is followed by text that says what it shows; the diagram never carries a fact on its own.

```
 1. build_context(conn, broker, now)      reads Alpaca and the database once
        → RiskContext                     everything risk knows right now
 2. for each signal: decide(request)      → how many shares, or why none
```

## Examples and privacy

The repo is public. In every guide:

- **Money is made up.** Never a real balance, equity, budget, profit or loss; say "every account number is made up" in the opening when a guide shows any.
- **IDs are masked.** A real order, fill or account ID has each letter replaced by `A` and each digit by `#` (`#A###A#A-A#AA-...`); a real time is replaced by a made-up one.
- **No server names, emails, personal paths or Discord IDs.** Use `example.database.windows.net` or `localhost\SQLEXPRESS`.
- Settings and constants are already public in the code: show their real values.

## Before a guide is done

- [ ] The opening and all eight sections are there, in order, with these headings.
- [ ] Every name in backticks exists in the code, and every value matches it.
- [ ] Every term a beginner wouldn't know is in "Words used here".
- [ ] Every failure in section 6 matches what the code does and alerts.
- [ ] No plan references, no history words, nothing from "Examples and privacy".
- [ ] `pytest tests/unit/test_no_plan_references.py` passes.
