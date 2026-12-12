# master-achen baseline (Task 1)

Fork-side document — never for upstream PRs.

## Pin record

- Branch: `master-achen`, dedicated worktree: `/home/achen/empty/master-achen-wt`
- Pinned at `3758fe34b627f1baa82bee4a489394cdac439756` (the survey-validated
  `origin/master` snapshot; every verdict in `port-v6.5-survey-2026-12.md`
  "master delta" was content-checked against this sha)
- `git rev-parse HEAD` verified equal to the pin at worktree creation
- aioquic floor for the migration: `>=1.9.0,<2.0.0` (rig venv pins 1.9.3);
  cryptography floor `>=48` (rig venv has 51.0.1)
- Scratch rig scripts created here: `tests/scripts/quic_rig_setup.sh`,
  `tests/scripts/quic_rig_probe.py` (see "Scratch rig" below)

## Baseline unit tests (vanilla master at the pin)

The OPERATIVE baseline runs in the `xpra-nvenc-build:latest` Docker container
(the host lacks `libxxhash-dev`, see the host note below). Both passes use the
same worktree mount; the summary counts below come from the
`tests/unittests/run` wrapper's own test summary (the container is `--rm`, so
the container exit code is not preserved; pass 2's wrapper exited 1 because
pre-existing failures exist).

Operative command (used for both passes; note it carries only two skip
flags — NOT the full CI skip set — so later "vs baseline" comparisons must
use this exact form). Both passes actually ran with the `:latest` tag, which
resolved to image ID `688e5b6bb819`; the ID is the pin (see the Pinned
comparison environment section):

```
docker run --rm --init --user 1000:1000 -v /home/achen/empty/master-achen-wt:/wt \
  -w /wt --tmpfs /tmp:exec -e HOME=/tmp 688e5b6bb819 bash -c \
  "env PYTHON=/usr/bin/python3 /usr/bin/python3 setup.py unittests \
   --skip-fail unit.client.splash_test --skip-slow unit.x11.x11_server_test"
```

### Pass 1 — container system python (NO aioquic)

Log: `/tmp/master-achen-baseline-test.log` (controller-run).

- Imported versions: **aioquic: not importable at all**
  (`ModuleNotFoundError: No module named 'aioquic'` under `/usr/bin/python3`
  as uid 1000); **cryptography: not importable either**. (The re-review
  assumed 0.9.25; the container actually ships neither — the silent-skip
  hazard is the same, only stronger.)
- Result: **successful 391, failed 82, ignored failures 1
  (unit.client.splash_test), skipped tests 11** (pipewire_capture,
  x11_server, portal_shadow_capture, wayland ×6, seccomp ×2).
- QUIC tests: all 5 `unit.net.quic.*` modules ran as **84 tests, 84 SKIPPED,
  all counted as "successful"** (ImportError-skip at `quic/common.py`'s
  aioquic >= 1.9 floor). This pass therefore says NOTHING about QUIC health —
  it exists only as the no-aioquic reference.

### Pass 2 — aioquic 1.9.3 + cryptography 51.0.1 (the QUIC-relevant baseline)

Log: `/tmp/master-achen-baseline-quic.log`.

- Same container invocation, prefixed with
  `pip install --user -q --break-system-packages 'aioquic==1.9.3' 'cryptography>=48'`
  (HOME=/tmp, so the packages land in `/tmp/.local/lib/python3.12/site-packages`,
  confirmed on the run's sys.path). `--break-system-packages` was REQUIRED:
  the image's /usr/bin/python3 is PEP 668 externally-managed and refuses a
  plain `pip install --user` (the controller's exact command failed with the
  PEP 668 notice; the flag matches the plan's own Task 0 mechanism).
- Imported versions: **aioquic 1.9.3, cryptography 51.0.1** (both from
  `/tmp/.local/lib/python3.12/site-packages`; the run's own python_libs dump
  confirms `aioquic: 1.9.3, cryptography: 51.0.1`).
- Result: **successful 393, failed 80, ignored failures 1
  (unit.client.splash_test), skipped tests 11** (same list as pass 1);
  wrapper exit 1.
- QUIC tests: **all 84 `unit.net.quic.*` tests ran, 0 skipped, ALL PASSED** —
  no QUIC module appears in the failed list.
- Delta vs pass 1: exactly two modules moved failed → pass with the modern
  crypto stack (`unit.auth.auth_fido2_test`, `unit.net.crypto_test`); no new
  failures. The **80 failures + 1 ignored + 11 skipped** of pass 2 are THE
  pre-existing baseline that later tasks compare against.

### Failure classification (pass 2's 80 failed modules)

The committed module identities are in the appendix at the bottom of this
file. Classification derives from each module's error in the pass-2 log.

**Environment-unavailable (78)** — the container lacks the dependency; these
failures say NOTHING about the code and must never be cited as evidence of a
regression (or of health):

| missing in the container | count | modules |
|---|---|---|
| Pillow (PIL) | 20 | codecs.pillow_encoder, codecs.color_range, codecs.icon_util, codecs.pillow_decoder, codecs.pillow_header, clipboard_proxy, net.rfb.encode, net.rfb.rfb, net.webcam_packet, server.capture_window_model, server.window.windowicon, server.windowshot, server.common, notifications.common (via `PIL_Image()` → None), client.encode, client.cairo, client.subsystem.server_setting, client.webcam_window, client.border, client.subsystem.notification_icons (six `ModuleNotFoundError: No module named 'PIL'` before the 600s timeout; the SIGABRT is downstream of the missing Pillow — the exception in `test_close_cannot_overtake_its_show` bypasses `decode.cleanup()`, leaving the decode worker alive) |
| Xvfb binary | 43 | all unit.x11.* except x11_server (skipped), server.shadow_server, server.server_auth, server.subsystem.{shadow,startdesktop,start,clipboard,display,input}_option/test, gtk_common.{cursors,icon_image,keymap,clipboard}, client.{moveresize,show_menu,keyboard_helper}, client.gtk3.{client_window,window_server_size,shape,window_mro,opengl_window_size}, client.gtk3.subsystem.display, client.subsystem.{keyboard,pointer,clipboard,display,popup_modal,window}, client.x11_client_test + client.x11_client_paint_test (the xpra server under test "failed to start" — its Xvfb spawn is unavailable) |
| GStreamer bindings (gi Gst) | 4 | audio.sink, audio.rtp_loss, audio.meter, audio.src |
| paramiko | 4 | net.ssh_server, net.ssh_command, net.ssh, server.core (`xpra/server/ssh.py:18` imports paramiko unconditionally; `mock.patch("xpra.server.ssh.make_ssh_server_connection")` resolves the target via `pkgutil.resolve_name`, surfacing the ImportError as the reported `AttributeError: module 'xpra.server' has no attribute 'ssh'`) (paramiko is missing on the HOST too) |
| python3-dbus | 2 | notifications.dbus_backend, server.subsystem.notification |
| PyYAML | 1 | net.packet_encoding |
| PyOpenGL | 1 | client.opengl_backing |
| git binary | 1 | scripts.source_metrics |
| dbus-launch binary | 1 | server.dbus |
| wayland subsystem not built in the image | 1 | server.subsystem.landlock |

**Established product failures (2)** — no missing dependency explains them;
these are the failures later tasks must actually move:

| module | evidence (pass-2 log) |
|---|---|
| unit.codecs.video_datagram_test | openh264 decoder `RuntimeError: 'out of memory due to new request' (0x4000)` mid-decode |
| unit.client.subsystem.window_draw_test | lost-frame ack assertion `0 != 1` plus an `IndexError` — datagram draw-fragment path |

Reclassification evidence for the two modules moved OUT of the product bucket
(codex finding, ruling accepted):

- `unit.server.core_test` → paramiko bucket: verified statically —
  `xpra/server/ssh.py:18` `import paramiko` at module top level.
- `unit.client.subsystem.notification_icons_test` → Pillow bucket: REPRODUCED
  at the pin — with the built pin tree and the host interpreter (Pillow
  10.2.0 present), the module passes completely:

  ```
  cd /home/achen/empty/master-achen-wt/tests/unittests
  PYTHONPATH=.:/home/achen/empty/master-achen-wt/dist/python3.12/usr/lib/python3/dist-packages \
    /usr/bin/python3 unit/client/subsystem/notification_icons_test.py
  Ran 9 tests in 0.041s
  OK          (exit 0)
  ```

  (codex's independent run agrees: all nine tests pass with host Pillow.)

**Per-task rule:** every task that modifies a subsystem must run that
subsystem's existing unit subset in an environment where its deps EXIST —
audio and opengl subsets on the HOST `/usr/bin/python3` (has gi/GStreamer,
PyOpenGL 3.1.7, PIL 10.2.0, dbus, yaml, Xvfb, git, dbus-launch), QUIC subsets
in the container with the rig interpreter (aioquic 1.9.3). Environment-
unavailable skips may never be counted as passing evidence for that task.

### Pinned comparison environment

- Image: pin by ID, never by the mutable `:latest` tag — **`688e5b6bb819`**
  (`xpra-nvenc-build:latest` as of the baseline, built 2026-10-06, 6.7GB).
- Operative form (exact pinned install; every version is what pass 2 actually
  resolved, per the run's python_libs dump):

```
docker run --rm --init --user 1000:1000 -v /home/achen/empty/master-achen-wt:/wt \
  -w /wt --tmpfs /tmp:exec -e HOME=/tmp 688e5b6bb819 bash -c \
  "pip install --user -q --break-system-packages aioquic==1.9.3 cryptography==51.0.1 \
   pylsqpack==1.1.3 pyOpenSSL==26.5.1 cffi==2.1.1 pycparser==3.12 attrs==26.1.0 \
   certifi==2026.11.20 service-identity==26.1.0 typing_extensions==4.16.0 && \
   env PYTHON=/usr/bin/python3 /usr/bin/python3 setup.py unittests \
   --skip-fail unit.client.splash_test --skip-slow unit.x11.x11_server_test"
```

- Image-provided dependencies are NOT reinstalled (they come with image ID
  `688e5b6bb819`, which is why the ID itself is part of the pin): PyGObject
  3.48.2, pycairo 1.25.1, Cython 3.0.12, setuptools 68.1.2, pip 24.0,
  wheel 0.42.0, packaging 24.0.
- Rule: ANY environment mismatch — image ID or any resolved dependency
  version — invalidates a comparison, intentional or not. When the image or
  deps change intentionally, BOTH the baseline and the candidate must be
  re-run in the new environment and this section updated.

### Host-env baselines: audio + opengl subsets (at the pin, BEFORE Tasks 5/6)

Run 2026-12-11 on the host with `/usr/bin/python3` (deps verified present:
gi/GStreamer, PyOpenGL 3.1.7, Pillow 10.2.0, dbus, yaml, Xvfb, git,
dbus-launch; paramiko absent) against the pin's built tree
(`/home/achen/empty/master-achen-wt/dist/python3.12/usr/lib/python3/dist-packages`,
the container pass-1 build). Invocation per module:
`cd tests/unittests && PYTHONPATH=.:<pin tree> /usr/bin/python3 <module.py>`.

**unit.audio.* — ALL 12 modules pass (baseline: green).**

| module | result |
|---|---|
| audio.common_test | 2 tests, OK |
| audio.device_monitor_test | 7 tests, OK (skipped=6) |
| audio.gstreamer_util_test | 26 tests, OK |
| audio.keepalive_test | 7 tests, OK |
| audio.lossy_codec_test | 14 tests, OK (skipped=1) |
| audio.meter_test | 6 tests, OK |
| audio.pactl_test | 11 tests, OK |
| audio.rtp_loss_test | 11 tests, OK |
| audio.sink_test | 4 tests, OK |
| audio.src_test | 10 tests, OK |
| audio.stream_packet_test | 38 tests, OK |
| audio.wrapper_test | 5 tests, OK |

141 tests, 134 passed + 7 skipped, 0 failed. This is the baseline Task 5
compares against; any audio regression must show up HERE, not in the
container (whose audio failures are just the missing GStreamer bindings).

**opengl subsets — partial: GLX-window tests cannot establish a baseline on
this host.**

| module | result |
|---|---|
| client.opengl_eligibility_test | 9 tests, OK |
| client.opengl_scaling_test | 22 tests, OK |
| client.pyglet_window_test | 0 ran, 1 skipped (OK) |
| client.opengl_backing_test | 56 tests: 55 pass, 1 error — `setUpClass (TestGLInit)`: `RuntimeError: could not connect to X server on display ':103' after 10 seconds`, preceded by `Authorization required, but no authorization protocol specified` (the desktop session's XAUTHORITY leaked into the run; master's `process_test_util.py:171-173` has the xauthority setup COMMENTED OUT). With XAUTHORITY unset, the auth errors vanish but the process dies mid-suite on `X Window System error 'GLXBadFBConfig'` from the spawned Xorg's GLX |
| client.gtk3.opengl_window_size_test | fails: same `GLXBadFBConfig` X error (Gdk) |

`GLXBadFBConfig` on the spawned Xorg is a host GLX environment limitation
(NVIDIA host, mismatched GLX vendor/FB configs), not established product
behavior. Task 6's comparison baseline on this host is therefore the
non-GLX logic subsets (eligibility + scaling, 31 tests green); the
GLX-window modules (opengl_backing, gtk3/opengl_window_size) need a
working GLX environment (CI-style Xvfb+llvmpipe or equivalent) before
their results can serve as a baseline — flagged for the controller.

### QUIC gate (binding for Tasks 3/5/7/8/10)

QUIC-touching tasks run their unit subsets under the rig interpreter
(aioquic 1.9.3) in this same container form (image ID `688e5b6bb819`,
`-e HOME=/tmp`, and the EXACT pinned install from the Pinned comparison
environment section). **A skipped QUIC test counts as a FAILED gate, not a
pass** — pass 1
had NO aioquic installed at all, and every `unit.net.quic.*` module still
reported OK while testing nothing: each module's own summary line reads
`OK (skipped=N)` (27+11+16+14+16 = 84 across the five modules), and the
wrapper counts those modules as successful.

### Host-run note (superseded for the baseline, still true)

Running the suite directly on the host fails at build time: the core Cython
module `xpra.buffers.xxh` links libxxhash (`setup.py`:
`tace(cython_ENABLED, "xpra.buffers.xxh", "libxxhash", ...)`, built
unconditionally with `cython_ENABLED`), and the host has the runtime lib but
not `libxxhash-dev` (candidate `0.8.2-2build1`, not installed):

```
ValueError: ERROR: call to 'pkg-config --libs libxxhash' failed (err=Package libxxhash was not found in the pkg-config search path.
Perhaps you should add the directory containing `libxxhash.pc'
to the PKG_CONFIG_PATH environment variable
Package 'libxxhash', required by 'virtual:world', not found
)
failed to build
```

Two environment wrinkles for host-side runs (still relevant for the rig):
1. `python3` on PATH resolves to `/opt/nflx/python3` (3.13, no
   setuptools) — the canonical interpreter is `/usr/bin/python3`.
2. `tests/unittests/run` uses `PYTHON=${PYTHON:-python3}`, so invoke it as
   `PYTHON=/usr/bin/python3` (or export that when running
   `setup.py unittests`).

## Scratch rig

- `tests/scripts/quic_rig_setup.sh` — builds `/tmp/quic-rig`: venv with system
  site-packages (for gi) over `/usr/bin/python3`, installs `aioquic==1.9.3` +
  `cryptography>=48`, and puts the ABSOLUTE worktree path on the venv's import
  path via a `xpra-worktree.pth` written into the venv's site-packages (path
  discovered with `sysconfig`, not hardcoded) — so `$R/venv/bin/python`
  resolves the WORKTREE code over the system-installed xpra in
  `/usr/lib/python3/dist-packages` with no environment sourcing (verified:
  worktree path precedes dist-packages on `sys.path`). It also writes
  `/tmp/quic-rig/rig-env.sh` exporting `WT` and `R` for scripts that reference
  them. The worktree must have its Cython extensions built in-place
  (`python3 setup.py build_ext --inplace`) — the worktree shadows the system
  xpra entirely, so mixed imports are avoided only when the worktree is
  self-sufficient.
- `tests/scripts/quic_rig_probe.py` — standalone aioquic h3 probe: ALPN
  `["h3"]` (master advertises `H3_ALPN` only; `siduck`/H0 are gone),
  `--server-name` settable (defaults to host), two passes: `CERT_NONE`
  handshake with peer-chain dump, then `CERT_REQUIRED` against the system
  trust store. Prints `VERIFY OK` (exit 0) or the exact failure (exit 1).
- Rig server (Tasks 3/5/7/8/10):
  `"$R/venv/bin/python" "$WT/xpra/scripts/main.py" start :<free-display> --no-daemon
  --bind-quic=127.0.0.1:<free-port> --ssl-cert=$HOME/.xpra/ssl-cert.pem
  --ssl-key=$HOME/.xpra/key.pem --auth=none --systemd-run=no
  --xvfb="Xorg -noreset +extension GLX +extension RANDR +extension RENDER
  -config $HOME/.xpra/xorg.conf"` (log to file; free display/port via socket
  probing, `ServerTestUtil.find_free_display()` style). Stop by killing the
  recorded pid.
- Rig client: the server binds on 127.0.0.1, so connect to loopback and keep
  certificate hostname verification against the real cert's CN via master's
  ssl option (`--ssl-server-hostname` → `ssl_server_hostname` → ssl-options
  `server-hostname` → `connect_to_quic` → `QuicConfiguration.server_name`,
  verified in `xpra/net/quic/client.py:_make_quic_configuration`):
  `"$R/venv/bin/python" "$WT/xpra/scripts/main.py" info
  quic://127.0.0.1:<port>/ --ssl-server-hostname=orbital.oceanfish.org`
- Rig smoke test (Task 1): `quic_rig_setup.sh` ran clean — venv reports
  aioquic 1.9.3 / cryptography 51.0.1. The probe was exercised on both failure
  paths and a real handshake:
  - vs a closed UDP port: `PASS1 FAILED: TimeoutError` after the requested
    timeout, exit 1.
  - vs the live server `orbital.oceanfish.org:10000` (still aioquic 0.9.25 +
    the P-384 cert, pre-Task-0): `PASS1 FAILED: ConnectionError` **with the
    QUIC close reason captured: error_code=296 frame_type=6 reason='No
    supported signature algorithm'** — exactly the known pre-migration
    failure, which proves the probe's detail capture works end to end.
  - Success path proven against an in-process aioquic 1.9.3 TLS server
    (throwaway self-signed ECDSA P-256 cert, CN/SAN `rig.test`, /tmp harness,
    no xpra build needed): pass 1 dumped the peer chain
    (`cert[0]: subject='CN=rig.test' ... sigalg=ecdsa-with-SHA256`), and pass 2
    printed `VERIFY OK` (exit 0) when the harness trusted the throwaway CA.
    Negative control with the unmodified trust source: pass 2 correctly
    rejected the self-signed cert (`error_code=298 reason='self-signed
    certificate'`), so pass 2 verifies rather than vacuously passing.
  - The full rig E2E (xpra server started from the worktree) still needs a
    BUILT worktree tree, blocked by the missing `libxxhash-dev` (above). First
    task after that dep lands should redo the smoke test with a rig server on
    a free display/port.
  - The first xpra-level rig smoke test (real xpra server + client over QUIC)
    is a prerequisite for the QUIC tasks; it is satisfied by Task 3 Step 5.

## Carry manifest

Source documents (both live in the MAIN checkout, not committed here):

- `/home/achen/empty/xpra-src/port-v6.5-survey-2026-12.md` — the carry-list
  survey: triage of the whole achen stack; its "master delta" section
  re-verdicts every carry candidate against `origin/master` by content grep.
  Those verdicts were content-validated at pin `3758fe34b6`.
  sha256 `18e193b97f5042587d8994673e5eb1e2f519821b76d44f6ee720119950819bcc`.
- `/home/achen/empty/xpra-src/docs/superpowers/plans/2026-12-11-master-achen-migration.md`
  — the migration implementation plan; the "Task N" values below refer to its
  task numbering.
  sha256 `5991274dae717db2032f93193190cbeab896ca1183f6d28b58d9f8acc4525a3d`
  (snapshot as recorded at Task 1; the plan file keeps evolving during
  execution, the survey does not).

Every row of the survey's "master delta" (origin/master `3758fe34b6`) mapped
to its task in the plan, or recorded as an exclusion with a reason. No row
unmapped. Row counts: 50 table rows =
55 commits; plus `d5fb64c85` from the survey's PARTIAL section (absent from
the master-delta table, present in the controller mapping) = **56 commits
accounted for**: 48 carried (43 clean CARRY + 5 partial/adapted), 8 excluded.

### Carried — fork infra (27 commits) → Task 2

| sha | subject | notes |
|---|---|---|
| `3bbecf8ea` | Windows ARM64 CI workflow | |
| `62b7c2bbe` | ARM64 CI trigger | |
| `863c46812` | --no-printing in ARM64 CI | |
| `17faf2852` | verpatch in ARM64 CI via NuGet | Task 2 Step 1: first check master's native `BUILD.py` verpatch support — may replace the NuGet dance |
| `a599c683c` | ARM64 build-flag cleanup | |
| `1dcd2c49b` | CLAUDE.md porting guidelines | overlay on master's own CLAUDE.md |
| `bcb7efa38` | installer EULA skip | |
| `6e0c2c1e0` | installer Finish page / parallel compression | |
| `31f0047d6` | ARM64 unit test workflow | |
| `426103196` | ARM64 installer-only | |
| `56bdbda52` | CLAUDE.md copyright rules | overlay |
| `fee199260` | Node.js 24 runtime | |
| `dc32dbc86` | CLAUDE.md Sponsored-By | overlay |
| `4303b6381` | windows matrix workflow + x64 | |
| `a909b5e58` | daily cache-warm build | |
| `470878c86` | arch-specific CFLAGS | |
| `e53721a27` | pacman self-upgrade two-pass | |
| `0e14921196` | Docker .deb build | |
| `03922f594` | build-deb cuda/parallel | |
| `57e5dd843` | build-deb gdb symbols | |
| `812fb99f5` | Docker nvenc build | |
| `ed72ecfa4` | nvenc reinit-storm spec doc 1 | |
| `99cdcc638` | codex prose-review header doc | |
| `53ad3efe8` | reinit-storm spec pass 3 | |
| `0368e97d0` | reinit-storm spec pass 4 | |
| `fa5afa4b0` | reinit-storm spec pass 4 (codex+Andrew) | |
| `0b05470cff` | reinit-storm spec pass 5 | |

(The master-delta table collapses the six docs as `ed72ecfa4…0b05470cff`.)

The three "new since June" commits the plan's Task 2 list also carries:

| sha | subject | notes |
|---|---|---|
| `26ef9d7b9f` | build-deb Cython pin | |
| `b5f7269ce5` | cx_Freeze via pip | |
| `25d16a5fb6` | CLANG64 migration | |

Note: the plan's Task 2 heading says "27 commits" but its list (these three +
the 27 above) totals 30; the manifest follows the list, and the Task 2
verification count must expect 30 + Task 1's commits.

### Carried — session info (3 commits) → Task 4

| sha | subject | notes |
|---|---|---|
| `a211a5e1e` | graph clip rectangle fix | still buggy at master `xpra/gtk/graph.py:171` |
| `4a1b02613` | tempo + dropout graph events | brings its own unit test |
| `a268b8f77` | grid 3 comment | |

### Carried — audio (3 commits + 1 half) → Task 5

| sha | subject | notes |
|---|---|---|
| `94933793f` | NetEQ-inspired jitter estimation | |
| `093a3e69f` | jitter measurement in audio subprocess | |
| `ec64bc908` | audio time-stretching (libsonic + SoundTouch) | |
| `d5fb64c85` | AV sync: adaptive controller + WASAPI low-latency sink | PARTIAL: carry the adaptive-controller half only; WASAPI sink half already in master (`sink.py:58-59`) |

### Carried — QUIC (4 commits) → Task 7 / Task 9 / Task 10

| sha | subject | task | notes |
|---|---|---|---|
| `a9ed1c968` | route client input to dedicated substreams | Task 7 | caps name `quic.substreams` (NOT `enable-substreams`); redesigned for master's datagram architecture |
| `876249263` | winloop 0.6.0 build-from-source for Py3.14 | Task 9 | decision gate: carry or drop, recorded either way |
| `79badbb26` | pin winloop to 0.6.0 (0.6.2 x64 crash) | Task 9 | same gate as `876249263` |
| `a528613bd` | QUIC HOL benchmark tool | Task 10 | measurement instrument for the priority A/B; Task 7 Step 5 also adapts it (or a keyboard-roundtrip probe) for input RTT |

### Carried — misc / QUIC re-port (7 commits, 4 partial/adapted) → Task 6 / Task 3 / Task 8 / Task 7

| sha | subject | task | notes |
|---|---|---|---|
| `02d24e35b` | strip alpha from text-classified windows | Task 6 | master `compress.py:889-892` still browser-only |
| `90311d13d` | Intel bleed-through workaround | Task 6 | PARTIAL: Intel hunks only (gl_context / client_window / glarea_backing / backing), NOT `set_app_paintable`; reconcile with upstream `e7c95b2cd7` (#4954) |
| `0a7b7c2ae` | reload-ssl control command | Task 3 | |
| `9ecf72cc53` | reload-ssl core registration | Task 3 | |
| `f40084c19` | QUIC substreams: raw streams | Task 8 | PARTIAL: substream design superseded by master datagrams — carry the embedded zombie handling (READ_TIMEOUT watchdog leg); the other two zombie legs have no master equivalent at all and are ported in Task 8 regardless |
| `f49f70281` | #4891 async handshake wait w/ timeout | Task 8 | PARTIAL: the fast-open leg is covered in-master (`_watch_handshake` watcher with CONNECT_TIMEOUT, scheduled only on the fast-open path — `client.py:387-394`); the NON-fast-open connect awaits `wait_connected()` UNBOUNDED, so the missing CONNECT_TIMEOUT bound there is implemented in Task 8 (added to the plan); verified against a nonresponsive endpoint in Task 8's rig run |
| `2937e7ef1` | per-stream parse state isolation | Task 7 | survey's DROP(superseded) verdict applied only to the no-raw-streams world; controller mapping re-carries the parse-state isolation onto master's single-`ReceiveState` socket_handler for input substreams |

### Excluded (8 commits)

| sha | subject | reason |
|---|---|---|
| `33afd08e1` | nvenc UAF __dealloc__ guard (#4890) | DROP(in-master): merged upstream at `encoder.pyx:1310-1345`, improved (Py_INCREF keeps the CUDA context pushed) |
| `a9b712057` | clean codecs before init_vars (#4890) | DROP(superseded): master restructured codec cleanup into `video_pipeline.py` (encode-thread cleanup); no `WindowVideoSource.cleanup` re-entry left to fix |
| `9dd3467cc` | surface TLS errors in QUIC client | DROP(superseded): master `client.py:335-363` `_watch_handshake` + `handshake_failed(SSL_CERTIFICATE_VERIFY_FAILURE)` covers the function; `format_tls_error` helper itself not carried |
| `e01fa99bc` | prioritize realtime QUIC streams | CONDITIONAL (superseded today): master's realtime channel = datagrams (`DATAGRAM_PACKET_TYPES`) + #4202 congestion control — but "no multiple app streams" no longer describes the post-Task-7 system (input substreams exist); whether ANY prioritization is restored is decided by Task 10's empirical gate, which includes a client→server bulk contention leg |
| `d9bdb1ce7` | caps negotiation + certifi CA fallback | DROP(superseded): certifi fallback already in master (`client.py:315-323`); caps half superseded by master's `datagram-packet-types` negotiation — Task 7 re-introduces `quic.substreams` negotiation under its own wire contract |
| `b1b44a89a` | #4891 close quic endpoint during cleanup | DROP(superseded): master `listener.py:240-260` has `close_endpoint()`/`cleanup()` |
| `7dcfa32ca` | #4891 stop asyncio loop | DROP(superseded): master `xpra/net/aio/thread.py:181-187` `stop_threaded_loop()` |
| `0b051e965` | #4891 fail fast on handshake failure | DROP(superseded): master `client.py:341,356-362` `handshake_failed()` → InitExit |

Also verified covered on master (no action, per survey footnote): orphaned
`614b5c203c` (nvenc h265 lossless + prefer h265) — `LOSSLESS_CODEC_SUPPORT`
and the `h265,av1,h264` order are already upstream.

## Appendix: pass-2 baseline failure identity (committed)

Verbatim from the pass-2 run summary (`/tmp/master-achen-baseline-quic.log`,
the ephemeral log; this committed copy is the durable record for "vs
baseline" comparisons). Format: `<module> (<exit code>)`.

Failed tests (80):

- unit.codecs.video_datagram_test (exit code=1)
- unit.codecs.pillow_encoder_test (exit code=1)
- unit.codecs.color_range_test (exit code=1)
- unit.codecs.icon_util_test (exit code=1)
- unit.codecs.pillow_decoder_test (exit code=1)
- unit.codecs.pillow_header_test (exit code=1)
- unit.clipboard_proxy_test (exit code=1)
- unit.notifications.dbus_backend_test (exit code=1)
- unit.notifications.common_test (exit code=1)
- unit.net.ssh_server_test (exit code=1)
- unit.net.rfb.encode_test (exit code=1)
- unit.net.rfb.rfb_test (exit code=1)
- unit.net.webcam_packet_test (exit code=1)
- unit.net.ssh_command_test (exit code=1)
- unit.net.ssh_test (exit code=1)
- unit.net.packet_encoding_test (exit code=1)
- unit.x11.desktop_model_test (exit code=5)
- unit.x11.keyboard_test (exit code=5)
- unit.x11.window_geometry_test (exit code=5)
- unit.x11.composite_test (exit code=5)
- unit.x11.display_util_test (exit code=1)
- unit.x11.selection_request_test (exit code=1)
- unit.x11.loop_test (exit code=1)
- unit.x11.randr_test (exit code=1)
- unit.x11.window_test (exit code=5)
- unit.x11.selection_notify_test (exit code=1)
- unit.x11.clipboard_incr_test (exit code=1)
- unit.x11.clipboard_atoms_test (exit code=1)
- unit.x11.gtk_bindings_test (exit code=1)
- unit.x11.clipboard_filter_test (exit code=1)
- unit.server.shadow_server_test (exit code=1)
- unit.server.capture_window_model_test (exit code=1)
- unit.server.window.windowicon_test (exit code=1)
- unit.server.dbus_test (exit code=1)
- unit.server.windowshot_test (exit code=1)
- unit.server.core_test (exit code=1)
- unit.server.server_auth_test (exit code=5)
- unit.server.subsystem.shadow_option_test (exit code=1)
- unit.server.subsystem.notification_test (exit code=1)
- unit.server.subsystem.startdesktop_option_test (exit code=1)
- unit.server.subsystem.start_option_test (exit code=1)
- unit.server.subsystem.landlock_test (exit code=1)
- unit.server.subsystem.clipboard_test (exit code=1)
- unit.server.subsystem.display_test (exit code=1)
- unit.server.subsystem.input_test (exit code=1)
- unit.server.common_test (exit code=1)
- unit.audio.sink_test (exit code=1)
- unit.audio.rtp_loss_test (exit code=1)
- unit.audio.meter_test (exit code=1)
- unit.audio.src_test (exit code=1)
- unit.gtk_common.cursors_test (exit code=5)
- unit.gtk_common.icon_image_test (exit code=5)
- unit.gtk_common.keymap_test (exit code=5)
- unit.gtk_common.clipboard_test (exit code=1)
- unit.scripts.source_metrics_test (exit code=1)
- unit.client.encode_test (exit code=1)
- unit.client.cairo_test (exit code=1)
- unit.client.opengl_backing_test (exit code=1)
- unit.client.moveresize_test (exit code=1)
- unit.client.x11_client_paint_test (exit code=1)
- unit.client.subsystem.keyboard_test (exit code=1)
- unit.client.subsystem.window_draw_test (exit code=1)
- unit.client.subsystem.popup_modal_test (exit code=5)
- unit.client.subsystem.pointer_test (exit code=1)
- unit.client.subsystem.clipboard_test (exit code=1)
- unit.client.subsystem.display_test (exit code=1)
- unit.client.subsystem.window_test (exit code=1)
- unit.client.subsystem.server_setting_test (exit code=1)
- unit.client.subsystem.notification_icons_test (timed out after 600 seconds, exit code=-6, killed by SIGABRT)
- unit.client.show_menu_test (exit code=1)
- unit.client.gtk3.client_window_test (exit code=5)
- unit.client.gtk3.window_server_size_test (exit code=1)
- unit.client.gtk3.shape_test (exit code=1)
- unit.client.gtk3.subsystem.display_test (exit code=1)
- unit.client.gtk3.opengl_window_size_test (exit code=5)
- unit.client.gtk3.window_mro_test (exit code=5)
- unit.client.keyboard_helper_test (exit code=1)
- unit.client.webcam_window_test (exit code=1)
- unit.client.x11_client_test (exit code=1)
- unit.client.border_test (exit code=1)

Ignored failures (1):

- unit.client.splash_test (exit code=1)

Skipped tests (11):

- unit.codecs.pipewire_capture_test
- unit.x11.x11_server_test
- unit.server.portal_shadow_capture_test
- unit.wayland.linkage_test
- unit.wayland.keyboard_config_test
- unit.wayland.clipboard_test
- unit.wayland.bell_test
- unit.wayland.window_test
- unit.wayland.manager_test
- unit.seccomp.encoding_test
- unit.seccomp.seccomp_test

### Case-level identities for the product-failure modules

Case-level failing-test identities are required ONLY for the modules in the
"established product failures" bucket (currently 2). Comparison rules:

- An already-failing MODULE must be compared at case level: the failing
  test-case names and error signatures below are the baseline. A candidate
  run fails the gate if any NEW case fails in such a module, or an existing
  failing case's error signature changes.
- Any TIMEOUT where case-level comparison is unavailable requires explicit
  investigation before the run can be accepted.
- Environment-unavailable modules stay governed by the per-task
  whole-subset-must-pass rule; their case-level detail is not tracked.

| module | failing case | error signature (pass-2 log) |
|---|---|---|
| unit.codecs.video_datagram_test | test_openh264_conceals_missing_slices | `RuntimeError: openh264 frame decoding error 'out of memory due to new request' (0x4000)` at `openh264/decoder.pyx:290` |
| unit.client.subsystem.window_draw_test | test_partial_after_timeout | `IndexError: list index out of range` at `client.drawn[0]` (`window_draw_test.py:298`) |
| unit.client.subsystem.window_draw_test | test_lost_frame_is_acked | `AssertionError: 0 != 1` (`len(client.acks)`, `window_draw_test.py:353`) |
