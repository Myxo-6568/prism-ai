# Prism

Prism is a PyQt6 research browser that combines persistent browsing with
AI-assisted tab distillation and editable research notes called **Spectrums**.

## Requirements

- Python 3.10 or newer
- A desktop operating system supported by PyQt6 and Qt WebEngine
- A Gemini API key for AI features (optional; ordinary browsing works without one)

## Install and run

Run these commands from the directory containing `test.py` and
`requirements.txt`.

### macOS and Linux

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
cp .env.example .env
# Add your Gemini API key to .env to enable AI features.
python test.py
```

### Windows (PowerShell)

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
Copy-Item .env.example .env
# Add your Gemini API key (and optional AWS credentials) to .env.
python run.py
```

### PyCharm (`venv`) setup

1. Open `PrototypeV3` as your project folder in PyCharm (or mark `PrototypeV3` as
   **Sources Root** if opening the parent repository).
2. Go to **Settings / Preferences -> Python Interpreter -> Add Interpreter ->
   Add Local Interpreter -> Virtualenv Environment** and create/select `.venv`.
3. Install dependencies when prompted from `requirements.txt` / `pyproject.toml`,
   or run `python -m pip install -e .` in PyCharm's terminal inside `.venv`.
4. Copy `.env.example` to `.env` (or set `GEMINI_API_KEY` and optional AWS S3
   keys in your PyCharm Run Configuration environment variables).
5. Right-click `run.py` and select **Run 'run'** (use `run.py` instead of
   right-clicking `test.py` so PyCharm runs the browser rather than test discovery).
6. To run unit tests in PyCharm or from a `venv` terminal:
   ```sh
   python -m unittest discover -s prism/tests -v
   ```

The `.env` file is optional for launching Prism. Without a key, browsing and
local Library/Spectrum features work; Gemini-powered requests display an error
until `GEMINI_API_KEY` is set. Get a key from
[Google AI Studio](https://aistudio.google.com/).

Keep `.env` private. It is excluded by `.gitignore`; only `.env.example` should
be uploaded. Never put API keys in source code or commit them to GitHub.

The first launch creates the app's database and browser profile in the
operating system's application-data directory. These files are not stored in
the project folder.

## Browser features

- Persistent browser profile and restored tabs
- Resizable vertical tabs with drag-to-reorder, pinning and bookmarks
- Light, dark and system themes with accent choices
- Keyboard shortcuts: Ctrl/Cmd+T (new tab), Ctrl/Cmd+W (close tab) and
  Ctrl/Cmd+L (focus address bar); press `8` to reopen the last used Spectrum
  and `9` to reopen the last closed Distill tab
- Distill selected tabs together or compare them; results are saved in Library
- Distill and Spectrum dialogs accept an optional research question so the AI
  can filter irrelevant page content and compare the attributes that matter
- Create and reopen Spectrums from pages, or start an empty note
- Create a Spectrum by selecting one or more open tabs in the Spectrum dialog,
  or use its dedicated "Create empty" action; selected sources are curated into
  an editable, cited research note
- Edit and reorder note blocks, add images, draw annotations, and chat about
  the note with Gemini
- Optional Gemini browser tools for reading open tabs, adding sourced content,
  opening a URL, searching, or distilling tabs. Prism asks for confirmation
  before chat tools open or navigate tabs.

Gemini requests run asynchronously. Distillations, Spectrums, chat history,
settings and saved images use Prism's SQLite/app-data storage. Browser cookies
and site data use the persistent Qt WebEngine profile. Their location is
managed by Qt under the operating system's application-data directory.

Some sites may restrict embedded browsers or show CAPTCHAs; Prism does not
bypass or automatically solve them. AI features also depend on Gemini
availability and applicable API quotas.

## Project layout

```text
prism/
  assets/       Local HTML, CSS, JavaScript and image assets
  browser/      Web profile and browser helpers
  distill/      Web extraction, Markdown rendering and Gemini worker
  spectrum/     Spectrum editor bridge and asynchronous AI chat
  storage/      SQLite database and repository layer
  ui/           Dialogs and shared UI helpers
test.py         Browser application launcher and main-window integration
distiller.py    Compatibility entry point for distillation helpers
```

See [setup_to_do_list.txt](setup_to_do_list.txt) for the setup checklist.
