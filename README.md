# AI Arena

Send one question to **Claude Code**, **Codex** and **Antigravity CLI** at the same time and read their answers side by side. Rate them, follow up, let **Grok** (or another model you choose) score them anonymously, and build up your own statistics on which model does best at what.

For multi-step goals that benefit from a coordinated team rather than a single side-by-side comparison, this repository also includes **[AI Arena Delegate](#ai-arena-delegate)** (`delegate/`): an independent local multi-agent orchestration service with OS-sandboxed CLI execution, explicit plan approval and hard call budgets.

Both services run locally on Python's standard library and SQLite with no third-party runtime dependencies. The AI Arena comparison interface is available in English, Chinese and Japanese.

![Comparing three answers side by side](docs/compare.png)

## Features

- **Side-by-side streaming**: answers stream into three columns, each showing the model actually used, elapsed time and status. Switch between formatted Markdown and raw text.
- **Studio and Classic interfaces**: open `http://127.0.0.1:8765/?ui=studio` (the default when launched from `AI Arena.app`) for the Studio workspace with dark/light themes, provider badges, selection summary and comfortable/compact density toggle, or `http://127.0.0.1:8765/` for the Classic view.
- **Remaining subscription quota**: the top bar reads remaining 5-hour and weekly subscription limits from Claude Code (`claude -p /usage`), Codex (`codex app-server`) and Antigravity (`agy usage --json`), showing each tool's tightest window at a glance. Hover for the full breakdown and reset times, or click to refresh.
- **Chat mode** (on by default): all three tools are coding agents whose built-in instructions favor short answers. Chat mode adds the same instruction to every tool, asking it to answer like a general-purpose assistant with a complete, structured answer; for advice or a plan, it asks for a recommendation and an example you can follow. Every tool gets identical instructions, so the comparison stays fair. Your question is stored as typed, and follow-ups keep the setting.
- **Attachments**: click the paperclip, drag files onto the question box, or paste them, to attach Word, Excel, PowerPoint, PDF, CSV, text or image files (up to 50 MB each), on the first question or a follow-up. AI Arena extracts the text and sends the same content to every tool, so the comparison stays fair. It also gives each tool the path of the original file so it can open images, charts or layout itself. Attachments show on each round and open with a click; **Rerun** reuses them, and Grok sees the same text when scoring. See [Attachments](#attachments).
- **Model and effort per tool**: pick a model and an effort level for each tool. Your choices are remembered. Antigravity's list is read from `agy models` at startup, so it shows the models your Google plan includes (for example Gemini 4 Neon), and the last list is cached in `models_cache.json`.
- **Optional OpenAI GPT column**: compare GPT-6.2 Sol or Astra through the OpenAI Responses API. It is hidden unless you set `ARENA_OPENAI_API_KEY` and turn on **Show OpenAI GPT** on the Setup page. It uses separate API credits, not a ChatGPT subscription. See [OpenAI API column](#openai-api-column).
- **Follow-up questions**: ask a follow-up under any round and each tool continues its own session (`claude --resume`, `codex exec resume`, `agy --conversation`). If Codex reports that its session is still held by another process (for example the Codex App), Arena forks the session with its full history (`codex exec fork`) and answers there, instead of failing. If a tool has no session ID from the last round, the earlier Q&A is added before the question instead. With **Include the other answers** (on by default), each tool also gets the other models' answers from the previous round, labeled by model, so you can ask them to compare, critique or combine the answers. Turn it off when you want each tool to answer on its own; rounds that saw the other answers are marked.
- **Continue in the tool itself**: the arrow button on each answer opens that session outside Arena. Claude continues in **Claude Desktop** (`claude --desktop --resume`), Codex opens in the **Codex App** (`codex://threads/<id>`), and every tool can continue in **Terminal** or copy its resume command. See [Continuing a session](#continuing-a-session).
- **Prompt library**: a panel on the right (click **Prompts** in the top bar) holds reusable prompts. Click one to insert it into the question box or follow-up box you used last. It comes with 77 built-in prompts in 13 categories (learning, writing, coding, decisions, work, research, fact-checking, follow-ups, documents, translation, everyday life, prompting, and reasoning tests for comparing the models on hard problems), shown in the interface language. Mark the parts you change each time as `{{placeholder}}`: the first one is selected after inserting, and Tab jumps to the next. Search, filter by category, pin, edit, delete, or save what you typed with **Save input**. See [Prompt library](#prompt-library).
- **Conversation feed**: each card is a conversation. Older rounds fold automatically, and a three-color bar on each card shows how each tool did in the latest round.
- **Reader mode**: expand long answers in place, or open a wide reading view and use ← → to switch between models.
- **Anonymous scoring by Grok**: after a round (automatically or on demand), the successful answers are shuffled, relabeled A/B/C and sent to Grok. Grok scores accuracy, completeness, clarity and usefulness and picks a best answer. Grok does not compete, which avoids a model favoring its own style. In the same call Grok also lists **disagreements and agreement**: each point where the answers differ (marked as conflicting facts, different advice or different emphasis), what each tool says, placed under that tool's column, and which position Grok finds more credible or how to check it, followed by the points all answers agree on. While it works, the page shows the elapsed time; scoring usually takes one to three minutes because Grok checks the facts in each answer. To score with another model, pick **Scoring model** on the Setup page: Claude, Codex or Antigravity can score too (Grok stays the default). A scoring model that also answered the round sees its own answer among the anonymized ones and may favor it.
- **Your ratings and stats**: give 1–5 stars, notes, and a best or tie for each round. The Stats page summarizes average score, win rate, time and length by tool, or by tool, model and effort, plus Grok's scores and how often your pick matches Grok's.
- **History**: search (including follow-ups), filter by tag, reopen or rerun.
- **Setup page**: checks whether each CLI is installed and signed in (Connected, Not signed in, Disconnected or Timed out), installs missing ones into `~/.ai-arena` with one click (no admin rights needed), and opens Terminal for the one-time sign-in. It also holds the settings: the **Scoring model**, whether the OpenAI column is shown, and whether new conversations are added to Claude Desktop, Codex App and Antigravity App.
- **macOS app**: double-click to start; it opens the Studio interface and quits by itself after 15 idle minutes.
- **English, Chinese and Japanese**: switch languages from the top-right corner. Everything follows the selected language: the interface, error messages and process logs, the instructions sent to the models, Grok's scoring prompt and comments, and the built-in prompts. All text lives in `locales/*.json`, so you can fix wording or add a language without touching the code. See [Languages](#languages).

![Follow-up questions continue each tool's own session](docs/follow-up.png)

## Getting started

You need Python 3.8 or later. The app launcher is for macOS; the web interface also runs on Linux.

```bash
git clone https://github.com/alanshen1/AI-Arena.git
cd AI-Arena
python3 arena.py          # opens http://127.0.0.1:8765 (append ?ui=studio for Studio)
```

Or double-click `macos/AI Arena.app`. If macOS says the app cannot be opened the first time, right-click it and choose **Open**.

On first use, go to the **Setup** page. For each missing tool, click **Install**, then **Sign in** and finish signing in in the Terminal window that opens.

| Tool | Command | Sign in with |
|---|---|---|
| Claude Code | `claude -p` | Claude account |
| Codex | `codex exec` | ChatGPT account |
| Antigravity CLI | `agy -p` | Google account |
| Grok CLI (scoring only) | `grok -p` | xAI / X account |

> Gemini CLI stopped supporting personal accounts on June 18, 2026 and has been replaced by Antigravity CLI. Gemini remains in the config, disabled by default; you can re-enable it if you have a paid Gemini API key.

## Updating

Pull the latest code (or replace `arena.py`, `arena.html`, `arena_openai.py`, `delegate/` and the whole `locales` folder), then click **Quit** in the top-right corner and start AI Arena again. Reloading the page is not enough: it loads the new page but keeps the old background service running. Your config and database are migrated automatically on the next start.

## AI Arena Delegate

`delegate/` is an independent local multi-agent orchestration service (`127.0.0.1:8766` by default) designed around strict execution governance: models only propose plans and produce task outputs, while the Delegate engine owns dispatch, capability boundaries, state transitions and hard call budgets. It never imports `arena.py` and keeps its own data root (`~/Library/Application Support/AI Arena Delegate` by default) and SQLite database (`delegate.db`).

### Architecture and safety model

- **Four roles and team presets**: configure an **Orchestrator** (turns a goal into a validated DAG plan), up to eight **Subagent** slots (execute tasks), a **Coordinator**, and a **Synthesizer** (combines verified upstream task outputs and evidence into the final report). Built-in presets cover mixed teams (Claude planning + mixed or Codex execution) and single-provider teams.
- **Orchestration patterns**: choose **Auto**, **Pipeline**, **Parallel**, **Routing**, **Group Chat**, or **Blackboard** in P1 (with **Supervisor**, **Handoff**, and **Magentic** defined in the policy layer for P2 review/coordination). Pattern selection enforces structural DAG checks without widening any tool's permissions.
- **Protected login confirmation**: the web console uses in-memory `Authorization: Bearer` tokens only (never cookies) under a strict `Content-Security-Policy`. Opening the console generates a one-time 6-digit login code that must be approved locally over the data root's Unix domain socket (`control.sock`) via `Delegate.app` or `delegate_launcher`.
- **Offline capability admission (`delegate_admission.py`)**: no CLI tool or model can run tasks until it passes real boundary checks on the local machine—verifying `sandbox-exec` confinement (blocking user files, writes outside the call directory, pasteboard access, and loopback control ports), `text_only` or per-call `read_files` isolation, concurrent directory isolation, and credential cleanup.
- **Two-phase preflight, plan approval and hard call budget**: preflight freezes an immutable material snapshot (tracking git files while excluding untracked files, suspected secrets, binaries and files over 1 MiB) and reserves an integer `call_limit`. No task runs until you approve the exact plan digest. Every subprocess is started through `delegate_launchpad.py`, which holds execution on a single release byte until the call's budget reservation is durably committed to SQLite.
- **Live SSE console and recovery**: state changes commit atomically with monotonic sequence numbers (`boot:seq`) streamed over Server-Sent Events, supporting pause/interrupt, early synthesis from partial results, task retry, role rebinding, budget increases, execution trace inspection and crash reconciliation. *(Note: the Delegate web console UI is currently in Chinese.)*

### Running Delegate

Start the loopback service from the repository root:

```bash
python3 -m delegate.delegate_server            # listens on http://127.0.0.1:8766
```

Open `http://127.0.0.1:8766` in your browser, then confirm the 6-digit login code from another Terminal tab:

```bash
python3 -m delegate.delegate_launcher pending
python3 -m delegate.delegate_launcher approve <6-digit-code>
```

On macOS, you can also build the native menu-bar launcher (`Delegate.app`), which starts the service, opens the browser, and shows a native confirmation dialog whenever a login is requested:

```bash
./delegate/assets/macapp/build.sh              # compiles Delegate.app next to delegate/
open Delegate.app
```

Before creating your first delegation, admit the CLI tools and models you want to use:

1. If Claude Code needs an OAuth token stored in the Delegate data root (`mode 0600`), run:
   ```bash
   python3 -m delegate.delegate_launcher store-token claude
   ```
2. Open **Settings → Tool Verification** in the Delegate console to copy the exact `delegate_admission` commands for your data root, stop the Delegate service, run the commands in Terminal (each runs a few real calls to verify sandbox and tool boundaries), and start Delegate again:
   ```bash
   python3 -m delegate.delegate_admission \
     --data-root "$HOME/Library/Application Support/AI Arena Delegate" \
     --tool codex --models default --access read_files
   ```

## Attachments

| Format | How the text is extracted |
|---|---|
| Word `.docx`, Excel `.xlsx`/`.xlsm`, PowerPoint `.pptx` | Built in (paragraphs and tables; one section per sheet or slide; a formula is shown when a cell has no saved value) |
| PDF | `pdftotext` if installed, otherwise macOS PDFKit |
| `.doc`, `.rtf`, `.odt` | macOS `textutil` |
| Text, Markdown, CSV, JSON, code | Read directly (UTF-8, GB18030 and Shift-JIS are detected) |
| Images and other files | No text; the tools get the file path and can open it themselves |

- Each file contributes up to 60,000 characters and each question up to 100,000; longer text is cut and the tools are told where to find the rest.
- Files are copied into `attachments/<round>/` next to `arena.py` and deleted with the conversation.
- The tools run in the workspace folder (`~/AI Arena` by default) or in the working folder you set, and Claude and Antigravity get `--add-dir` for the attachments folder; Codex can read the path in its default sandbox.
- A scanned PDF has no text layer. The tools can still open it, but only models that read images will see the content.

## Continuing a session

Claude Code, Codex and Antigravity keep their own history of every Arena round, but their desktop apps do not list sessions created from the command line. The arrow button on each answer (shown once it has finished) opens the session where you can keep working:

| Tool | Continue in the app | Continue in Terminal |
|---|---|---|
| Claude | Runs `claude --desktop --resume <id>`, which opens the session in the Code tab of Claude Desktop. Needs Claude Code v2.1.285 or later and a Claude subscription sign-in. | `claude --resume <id>` |
| Codex | Opens `codex://threads/<id>` in the Codex App. If the app does not show the session, use Terminal. | `codex resume <id>` |
| Antigravity | With **Sync conversations to Antigravity App** on (below), the conversation is copied into the desktop app and opens there. | `agy --conversation <id>` |

- **Add new conversations to Claude Desktop** (Setup page, off by default): after the first round of each new conversation, Arena runs `claude --desktop --resume` once for Claude's session, so it appears in the Claude Desktop sidebar under the workspace folder's group (**AI Arena** by default). Each session is added once; follow-ups keep using the same session. The session gets a title that sums up the question, written by a quick Claude Haiku call (not saved as a session); with the switch off, the title is the first line of the question. Claude receives chat-mode instructions through `--append-system-prompt`, so the conversation shows only your question. Claude Desktop opens the session when it is added. The result is written to Claude's process log.
- **Open new conversations in Codex App** (Setup page, macOS, off by default): after the first successful answer of each Codex session, Arena opens `codex://threads/<id>` once in the background, so the thread shows in the Codex App. Codex receives chat-mode instructions through `-c developer_instructions`, so the thread shows only your question.
- **Sync conversations to Antigravity App** (Setup page, off by default): after each successful round, Arena copies Antigravity's conversation from the CLI's store into the desktop app's store (`~/.gemini/antigravity`) and files it under the project for the folder the round ran in, so the full Q&A can be viewed and continued there. If you continued the conversation in the desktop app, Arena leaves the desktop copy alone instead of overwriting it.
- **Copy resume command** copies the command, including `cd` into the right folder, for use anywhere.
- Every thread runs in one folder: the working folder you set, or the workspace folder `~/AI Arena` (change it with `workspace` in `arena_config.json`, shown directly in the working folder input). Follow-ups always use the folder the thread started in, so each tool can find its session. In Claude Desktop you can also type `/resume` to pick any Arena session from the CLI list.
- What you do outside Arena does not come back to Arena's history. Don't continue a session in another app while Arena is still running a follow-up on it.

## Prompt library

- On a wide window the panel docks on the right and the page narrows to make room; on a narrow window it slides over the page and closes after you insert a prompt. Press Esc to close it. Whether it was open is remembered.
- The built-in prompts switch with the interface language. Prompts you write, and built-in ones you edit, keep the text you saved.
- Order: pinned prompts first, then your own (newest first), then the built-in ones by category. Using a prompt does not move it.
- A built-in prompt you delete stays deleted. **Restore built-in prompts** at the bottom of the panel adds back any you deleted without touching your own.
- The **Follow-up** prompts (compare the answers, what was missed, make it concrete) pair with **Include the other answers**; the **Documents** prompts pair with attachments.
- Prompts are stored in `arena.db`, so they survive a browser change or cleared cache.

## OpenAI API column

The OpenAI column calls the Responses API directly (`arena_openai.py`). The key is read only from the environment variable `ARENA_OPENAI_API_KEY`; it is never written to the config file or the database, and only this one request process receives it.

- From Terminal: `ARENA_OPENAI_API_KEY=… python3 arena.py`
- With the macOS app: run `launchctl setenv ARENA_OPENAI_API_KEY …`, then start the app. The app does not read `~/.zshrc`, and the `launchctl` setting lasts until you log out.

Requests are sent with `store: false`. Attachments are sent as extracted text only, because the API cannot open files on your computer. Follow-ups replay the earlier Q&A, since there is no CLI session to resume.

## Languages

All text for the comparison app is stored in `locales/<code>.json`. `arena.py`, `arena.html` and `arena_openai.py` contain only English and code. Each file has these sections:

| Section | Used for |
|---|---|
| `_meta` | Name shown in the language switch, the HTML `lang` value and the date format |
| `ui` | Web interface text |
| `msg` | Backend messages: errors and process log lines |
| `tools` | Sign-in hints and default model names for the built-in tools |
| `model` | Text sent to the models: chat-mode instructions, attachment, follow-up and history templates |
| `judge` | The scoring prompt, used by whichever scoring model is selected |
| `parse` | Words used to read model output in that language (for example the word for "Answer" or "tie") |
| `openai` | Error messages of the OpenAI column |
| `launcher` | Dialogs of the macOS app (read with `plutil`, so they work even without Python) |
| `prompts` | The built-in prompt library; the order in `en.json` is the catalog order |

To add a language, copy `en.json` to `<code>.json` (for example `ko.json`), translate the values, and restart AI Arena; it appears in the language switch automatically. Keys missing from a file fall back to English. Placeholders such as `{name}` and `{0}` must stay as they are; `{{...}}` in prompts marks the parts a user fills in.

## Files

| File | Purpose |
|---|---|
| `arena.py` | Comparison backend (HTTP, SSE streaming, subscription quota readers, SQLite) with a built-in copy of the web page |
| `arena.html` | Comparison web interface; used instead of the built-in copy when it sits next to `arena.py`, so you can edit it separately |
| `arena_openai.py` | Helper that sends one request to the OpenAI Responses API (used only by the optional OpenAI column) |
| `locales/` | All comparison interface text in each language: `zh.json`, `en.json`, `ja.json`. Required; keep it next to `arena.py` |
| `macos/AI Arena.app` | macOS launcher for AI Arena (`?ui=studio`) |
| `tests/` | Hermetic unit tests for AI Arena (no network or model calls): `python3 -m unittest discover -s tests` |
| `delegate/` | AI Arena Delegate multi-agent orchestration package: loopback HTTP/SSE server (`delegate_server.py`), execution and budget engine (`arena_delegate.py`), policy and DAG validator (`delegate_policy.py`), sandboxed CLI adapters (`delegate_adapters.py`), offline capability admission (`delegate_admission.py`), SQLite schema (`delegate/schema/`), static console (`delegate/static/`), and native macOS launcher source (`delegate/assets/macapp/`) |
| `delegate/tests/` | Hermetic test suite for Delegate using a scripted fake CLI (no real model calls): `python3 -m pytest delegate/tests -q` |

Created on first run and excluded by `.gitignore`:

- `arena_config.json`: commands, model lists, timeouts and effort options for each tool. Edit it or add new tools.
- `arena.db`: history, ratings, scores and your prompt library (SQLite).
- `arena.log`: launcher log.
- `attachments/`: files you attached, one folder per round.
- `models_cache.json`: the last model list read from `agy models` (also read by Delegate's team configuration drawer when present).
- `Delegate.app/`: built locally on macOS by `./delegate/assets/macapp/build.sh`.
- `~/AI Arena/`: the default workspace folder the comparison tools run in (outside the repository).
- `~/Library/Application Support/AI Arena Delegate/`: default data root for Delegate (`delegate.db`, `control.sock`, admission records and run artifacts).

## Configuration

```json
"claude": {
  "cmd": ["claude", "-p", "{prompt}", "--output-format", "stream-json", "--verbose", "--include-partial-messages"],
  "parser": "claude_stream",
  "model_flag": "--model",
  "effort_args": ["--effort", "{effort}"],
  "efforts": ["low", "medium", "high", "xhigh", "max"],
  "resume_args": ["--resume", "{session}"]
}
```

| Key | Meaning |
|---|---|
| `cmd` | Command to run; `{prompt}` is replaced by the question |
| `parser` | How to read the output: `claude_stream`, `codex_json`, `agy_stream` or `raw` |
| `model_flag` / `models` | Option used to pass the model, and the models offered in the picker |
| `effort_args` / `efforts` | Arguments used to pass effort (`{effort}` is replaced), and the levels offered |
| `resume_args` / `resume_pos` | Arguments used to continue a session for follow-ups (`{session}` is replaced) |
| `timeout` (top level or per tool) | Maximum total seconds for one run; default `600` globally, overridden per tool when set (Codex defaults to `1800` for tool-assisted runs) |
| `idle_timeout` (top level) | Seconds of complete silence (no output at all) after which a running tool is stopped as unresponsive; default 180. Raise it if long reasoning runs get stopped |
| `workspace` (top level) | Folder the tools run in when no working folder is set; default `~/AI Arena` |
| `continue_app`, `continue_desktop`, `continue_url`, `continue_terminal` | How the arrow button continues a session: the app's name, CLI arguments that open the desktop app, a deep link, and CLI arguments for Terminal. `{session}` is replaced with the session ID |
| `models_cmd` | Command that lists available models at runtime, e.g. `agy models` (runs in a pseudo-terminal when `pty` is set; the result is logged to `arena.log`) |
| `strip_env` | Environment variables removed before the tool starts (also when it scores or lists models). Claude removes `ANTHROPIC_API_KEY` and `ANTHROPIC_AUTH_TOKEN` so it always uses your claude.ai sign-in |
| `default_on: false` | Leave the tool unselected for new questions |
| `pty: true` | Run in a pseudo-terminal (Antigravity CLI can hang without a terminal) |
| `install_script` / `package` | One-click install method: a shell script, or an npm package |
| `role: "judge"` | Use this tool for scoring only, instead of competing (Grok by default). Any competing CLI tool can also score: pick it under **Scoring model** on the Setup page |
| `judge_args` | Extra arguments when the tool scores, e.g. Claude's `--no-session-persistence`, so scoring calls are not kept as sessions |
| `enabled: false` | Turn a tool off |

## Troubleshooting

| Symptom | What to do |
|---|---|
| A column says **Not installed** | Open **Setup**, click **Install**, then **Sign in**. If the tool is installed somewhere unusual, put its full path in `arena_config.json`. |
| Answers are much shorter than in the ChatGPT, Claude or Gemini apps | The CLIs are coding agents tuned for brevity, and the apps also use your personal memory. Turn on **Chat mode**. |
| AI Arena exits with **locales/en.json is missing** | The `locales` folder must sit next to `arena.py`. Copy it from the repository when you update. |
| Claude fails with **Invalid API key** | An `ANTHROPIC_API_KEY` from the environment took priority over your claude.ai sign-in. AI Arena now removes it before starting Claude (the process log says so). If it still fails, the key comes from somewhere else, such as `apiKeyHelper` in `~/.claude/settings.json`; run `claude` and type `/status` to see which sign-in it uses. Start AI Arena from the app rather than from another AI tool's terminal, which may carry its own keys. |
| Antigravity's model list only shows **Default** | `agy models` needs a signed-in session. Sign in on the Setup page and restart AI Arena. If the list is still empty, `arena.log` contains the raw output of `agy models`. |
| A Codex follow-up says the session is **already in use** | The Codex App or another `codex` process still holds the session. Arena forks it automatically and the log says so; the answer continues in the new session, which the arrow button then opens. |
| A column says **Sign-in required**, **Disconnected** or **No response** | Sign-in required: the tool is not signed in or its sign-in expired; click **Sign in now** in the column or on the Setup page. Disconnected: the tool could not reach its service; check your network. No response: the tool printed nothing for `idle_timeout` seconds and was stopped. The badge next to each tool's name in the question box shows the last known state. |
| Codex stays on **Generating** for a long time | Codex waits instead of failing when you are not signed in. Click **Sign in** for Codex on the Setup page. |
| An answer column is empty but marked **Done** | Open its **Process log**. If the output format was not recognized, the raw output is written there. |
| An attachment says **No text extracted** | It is an image, a scanned PDF or an unsupported format. The tools still get the file path. For a PDF on Linux, install `poppler-utils` for `pdftotext`. |
| Grok scoring takes minutes | This is normal; Grok verifies facts before it answers. To save time and quota, turn off auto-score and click the scoring button only on rounds you care about, pick a faster model next to the auto-score switch, or choose another **Scoring model** on the Setup page. |
| Scoring shows **failed** or **interrupted** | Hover over the message to see Grok's raw reply, then click **Retry scoring**. Scoring is interrupted if the background service restarts while it runs. |
| Grok scoring stops working | Grok uses your subscription's shared weekly usage pool (Grok Build, chat, images and voice combined). Paid features pause until the weekly limit resets. |
| Scoring fails on complex questions | Long rounds can exceed `judge_timeout` (900 seconds by default), or Grok's usage limit is reached (`402` or `429` in the raw reply). Pick another **Scoring model** on the Setup page and click **Retry scoring**. |
| A new feature does not appear after an update | Click **Quit** and start AI Arena again; see [Updating](#updating). |

## Privacy and safety

- Both servers listen on `127.0.0.1` only. AI Arena creates a random token per start and checks the `Host` header; Delegate enforces strict `Host` and `Origin` checks, local out-of-band login approval over a mode-`0700` Unix socket, and OS-level `sandbox-exec` confinement for every model call.
- Model output in AI Arena is sanitized with DOMPurify before rendering; Delegate's console builds DOM nodes directly without `innerHTML` under a strict `Content-Security-Policy` (`script-src 'self'; style-src 'self'`).
- Scoring hides which model wrote each answer, but an answer that names itself (for example, "As Claude…") can still give it away.
- The OpenAI API key is read only from the environment, passed only to the OpenAI request process, and never stored. Claude, Codex and Antigravity do not see it.
- Attachments stay on your computer, but their content is sent to every selected tool (and to the scoring model). Don't attach anything you would not paste into those services.
- If you set a working folder in AI Arena, the CLIs may change files in it. When comparing coding tasks, point it at a copy. In Delegate's `read_files` mode, tasks read an isolated read-only snapshot rather than your source directory.

## Screenshots

Comparing Claude, Codex and Antigravity with the prompt library open:

![Three answers side by side with the prompt library panel](docs/prompts-panel.jpg)

Grok's disagreements and agreement: each point where the answers differ, what each tool says under its own column, Grok's verdict, and the points all answers share:

![Disagreements and agreement between the answers](docs/disagreements.jpg)

## Third-party code

`arena.html` embeds [marked](https://github.com/markedjs/marked) (MIT) and [DOMPurify](https://github.com/cure53/DOMPurify) (Apache-2.0 / MPL-2.0), so formatting works offline.
