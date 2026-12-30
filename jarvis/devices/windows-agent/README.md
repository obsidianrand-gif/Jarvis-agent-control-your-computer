# Windows normal-user companion

`server.py` starts a **normal-user Windows tray application and WebSocket client**. It does
not start an unauthenticated LAN server and does not require a Windows service or an
administrator token. The orchestrator remains the policy authority: a device cannot bypass
the core execution grant or assert server-side `auth_verified`. The authenticated tray is
trusted for the explicit MEDIUM callback; HIGH risk always additionally requires server proof.

> **Verification status:** the Python security primitives and orchestrator flow have unit
> tests. The Win32 tray, OCR, audio/brightness, power, Tailscale, and real Windows hardware
> paths have **not** been executed on a Windows device in this environment. They fail
> explicitly when a required Windows API, driver, or optional dependency is unavailable.

## Install and configure

Use Python 3.12 on Windows. From the `jarvis/` project directory:

```powershell
py -3.12 -m venv .venv
.venv\Scripts\python -m pip install -e ".[windows]"
```

The `windows` extra supplies the tray, Win32, audio, screenshot, and OCR Python adapters.
OCR also requires a local [Tesseract](https://github.com/tesseract-ocr/tesseract) installation
available on `PATH`; it is not downloaded implicitly. Volume and brightness depend on the
audio endpoint and monitor exposing the corresponding Windows interfaces.

Create a user-only `.env` beside `server.py` (`.env` is ignored by Git) or set the same
variables in the current user's environment. Do not put real tokens in this repository.
The server loads that file without overriding real environment variables.

```dotenv
JARVIS_DEVICE_ID=windows-pc-01
JARVIS_ORCHESTRATOR_WS_URL=wss://jarvis.tailnet.example.ts.net/v1/devices/ws
JARVIS_DEVICE_API_TOKEN=replace-with-a-long-random-token

# Fixed non-interpreter executable and fixed arguments. Dynamic values, if needed,
# must be listed as exact allowed_arguments values or exact allowed_argument_sets sequences.
JARVIS_WINDOWS_COMMAND_ALLOWLIST='{"list_dirs":{"executable":"C:\\Tools\\list_dirs.exe","args":["--root"]}}'
JARVIS_WINDOWS_APP_ALLOWLIST='{"notepad":"C:\\Windows\\notepad.exe"}'
JARVIS_WINDOWS_FILE_ALLOWED_ROOTS=C:\Users\<you>\JarvisAllowed

# Optional exact window titles and fixed hotkey IDs/key sequences.
JARVIS_WINDOWS_WINDOW_ALLOWLIST='["Exact Notepad window title"]'
JARVIS_WINDOWS_HOTKEY_ALLOWLIST='{"mute":["ctrl","alt","m"]}'

# Fixed scripts only; run_powershell accepts a script_id, never script text.
JARVIS_WINDOWS_POWERSHELL_ALLOWLIST='{"inventory":"C:\\Scripts\\jarvis\\inventory.ps1"}'

# Power/lock requires both this opt-in and HIGH-risk orchestrator approval.
JARVIS_WINDOWS_ALLOW_POWER=0
JARVIS_WINDOWS_TELEMETRY_INTERVAL=60
```

Replace every placeholder. The command and app allowlists may be `{}` to disable those
operations, but a file root is still required because the sandbox is deny-by-default.
Use a dedicated, narrowly permissioned folder rather than `C:\\` or a user profile root.

### Command and PowerShell boundary

- `run_command` accepts only a `command_id` from `JARVIS_WINDOWS_COMMAND_ALLOWLIST`.
  The executable and `args` are fixed. `allowed_arguments` permits only exact listed
  values for one exact argument; multi-argument invocations require an exact
  `allowed_argument_sets` sequence. It is not a free-form argument string or a way to recombine
  values. Shell/interpreter dynamic arguments are rejected, and commands always use
  `shell=False`.
- PowerShell entries may contain only safe fixed switches and an absolute `-File` script
  path. Inline, encoded, and dynamic PowerShell commands are rejected. `run_powershell`
  uses the separate fixed-script map and accepts no caller-supplied script or arguments.
- `launch_app` and `close_app` use only `JARVIS_WINDOWS_APP_ALLOWLIST` executable paths.
  `focus_window` requires an exact title from the window allowlist; hotkeys require an
  ID from the hotkey allowlist. Secure-attention combinations are forbidden.

### File and privacy boundary

File read/write/delete/list, screenshot destinations, and OCR image paths are resolved
through `PathSandbox`. Traversal (including Windows trailing-dot/space variants), absolute
escapes, sibling-prefix paths, device paths, and symlink escapes are denied. Existing
Windows ACLs still apply; the sandbox is not a security boundary against malware running
as the same user. Use a separate restricted account for higher isolation.

Screenshots and OCR text can contain private information. They are returned only after the
declared risk approval and should be treated as sensitive in logs and planner context.

## Run manually

From the `jarvis/` project directory:

```powershell
.venv\Scripts\pythonw.exe devices\windows-agent\server.py
```

The tray displays a modal confirmation for each MEDIUM/HIGH request. MEDIUM needs an
explicit Approve/Deny choice. HIGH additionally needs a PIN or biometric proof, which is
sent only to the orchestrator for its configured server-side authenticator. Closing the
dialog denies the request. The tray does not persist the proof. Device-originated requests
use this tray flow. Plans initiated through the orchestrator's HTTP/planner API use the
existing HTTP confirmation endpoint; with one connected device (or `JARVIS_DEFAULT_DEVICE_ID`)
the resulting execution is still sent over the authenticated device socket.

The client connects to `wss://.../v1/devices/ws?device_id=...` with an `Authorization:
Bearer ...` header. TLS certificate verification is always enabled. `ws://` is accepted
only with the explicit `JARVIS_ALLOW_INSECURE_DEVICE_WS=1` development opt-in; do not use
it for Tailscale or untrusted networks.

On the orchestrator, configure the matching token and identity, for example:

```dotenv
JARVIS_DEVICE_API_TOKEN=replace-with-the-same-long-random-token
JARVIS_ALLOWED_DEVICE_IDS=windows-pc-01
# Optional when more than one device can be online:
JARVIS_DEFAULT_DEVICE_ID=windows-pc-01
```

`JARVIS_DEVICE_TOKEN_VAULT_KEY` can instead reference a token in the orchestrator vault.
Tailscale/WireGuard provides the network path; it does not replace this application
authentication. Do not expose the control plane directly to the public internet.

## Per-user startup and removal

The installer registers a **per-user logon task** with `RunLevel Limited`; it does not
install a Windows service, change firewall rules, or store credentials. Configure the
user environment or protected `.env` first, then run:

```powershell
powershell -NoProfile -File .\install-startup.ps1 `
  -PythonDirectory "$env:LOCALAPPDATA\Programs\Python\Python312"
```

Use `-Force` only after inspecting an existing task with the same name. Remove the logon
task with:

```powershell
powershell -NoProfile -File .\uninstall-startup.ps1
```

Uninstall does not delete Python, Tailscale, agent files, `.env`, or other secrets; remove
those separately after reviewing them. These scripts have not been executed on Windows
here and should be reviewed/tested on the target machine.

## Orchestrator protocol and telemetry

The authenticated socket carries `hello`, `action_request`, `confirmation_request`,
`confirmation_response`, `execute`, `action_result`, `result`, `telemetry`, and status
messages. Execution messages are sent only after `AgentLoop`/`PolicyGate` allows the
invocation. Confirmations are argument-bound, short-lived, and single-use. A device may
supply a PIN/biometric proof for verification, but `auth_verified` is rejected.

The client periodically publishes battery, CPU, disk, and online metrics. The orchestrator
stores them through `Scheduler.publish_telemetry` in a bounded telemetry-history table and
records offline status when the socket disconnects.

**This is telemetry history, not scheduled execution.** The Step 6 scheduling boundary is
unchanged: `Scheduler.schedule` still requires vault-encrypted payloads, plaintext action
payloads fail, and due-job fire-time dispatch remains unimplemented. No scheduled Windows
action is enabled by this companion.

## Risk declarations

| Tool | Risk / required consent |
| --- | --- |
| `launch_app`, `close_app`, `focus_window`, `send_hotkey` | MEDIUM: explicit confirmation |
| `clipboard_write`, `screenshot`, `set_volume`, `set_brightness` | MEDIUM: explicit confirmation |
| `type_text`, `clipboard_read`, `file_read`, `file_write`, `file_delete`, `file_list`, `ocr` | HIGH: explicit confirmation plus verified server PIN/biometric proof |
| `set_sleep_state`, `lock_workstation`, `run_command`, `run_powershell` | HIGH: explicit confirmation plus verified proof and power opt-in where applicable |

Unknown tools and unclassified tools are denied by default. LOW-risk core tools retain the
existing automatic behavior; no Windows action is silently reclassified as LOW by a device.

## Tests and limitations

From `jarvis/`:

```bash
pytest tests/test_windows_agent_security.py tests/test_windows_device_api.py tests/test_windows_client.py
```

The tests cover fixed command/argument allowlisting, inline PowerShell rejection, path
sandbox escapes/symlinks, core MEDIUM/HIGH confirmation flow, proof rejection, client
payload shape, and telemetry history. Real Win32 API calls, Windows Hello/biometric
verification, Tesseract output, monitor/audio capabilities, sleep/lock behavior, startup
task registration, and Tailscale connectivity require target-machine validation. Biometric
verification must be supplied by an orchestrator/OS verifier; the tray does not claim to
have verified Windows Hello by itself.
