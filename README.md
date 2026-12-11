A quick and easy way to produce a temporary email and view the inbox in the terminal via [mail.tm](https://mail.tm/) API.

## Usage

Run `TempEmail.exe` (or `uv run python main.py`) and choose how many addresses you want (1-10). To skip the question, pass the number with `-n`, e.g. `TempEmail.exe -n 5`.

Each inbox gets a nickname: alpha, beta, gamma and so on. New emails appear in the inbox you're viewing as they arrive, and you get a notice when another inbox gets one.

| Command | What it does |
|---|---|
| `alpha`, `beta`... (or `1`, `2`...) | Switch to that inbox and show its emails |
| `l` | List all inboxes |
| `c` | Copy the current inbox's address |
| `h` | Show help |
| `q` or Ctrl+C | Quit |
