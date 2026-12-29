# Industrial Safety Monitor — project audit

**December 29, 2026 | Windows | Python 3.12.10 | HEAD `fbf4856` plus local changes**

Source references below use the common root `D:\projects\tanmay\AI-surveillance-system\industrial_safety_ai`. Line numbers refer to the working copy, not necessarily the committed version.

**Verdict: suitable for controlled demonstrations only.** The desktop opens, but its selected model cannot detect people. Even valid alerts can be discarded when the operator changes the camera grid. Do not rely on this build as a workplace alarm or as the sole incident record.

## Evidence and limits

- Ran `python -m pytest -q --tb=short` against a temporary copy of the Python sources and tests, without the live database, local settings or weights. **29 passed in 9.96 s** with offscreen Qt and SMS disabled. `python -m pip check` found no broken installed requirements. This is not a clean install test.
- Streamlit AppTest rendered the initial page without exceptions. The installed version warned about `use_container_width`. No uploaded video was analyzed.
- Ran the resolver against the actual model folders and examined checkpoint label metadata. Reproduced the pending evidence mismatch using synthetic events. Other findings follow from source inspection; risks describe possible outcomes, not observed incidents.
- No live camera fault injection, outbound messaging, accuracy evaluation, multi-camera load test, visual accessibility test or production data inspection. This review cannot establish recall, false alarm rate, latency, or the absence of other defects.

## P0 — fix before relying on monitoring

### 01. The desktop selects a fire-only and smoke-only model (verified)

`core/model_utils.py:6–23` returns the first sorted checkpoint in the models directory. `ui/main_window.py:254–261` consults the configured default only if discovery fails. On this machine the result was `models/fire_smoke.pt`: **0 smoke, 1 fire**. The other checkpoint there also has just those two classes. Desktop tracking uses one checkpoint per camera (`core/inference_manager.py:141–150`); `zone_monitor.py:45` requires `person`. Consequently person-based intrusion, PPE and knife events cannot come from this selection. The web app's supplementary model path does not fix desktop coverage.

**Fix and verify:** Configure primary and supplementary models by role. Validate normalized labels against enabled rules and persistently display unavailable features. Test with both checkpoint files present, plus a known person crossing a zone. Do not assume a general-purpose model covers PPE.

### 02. Shrinking the grid suppresses alerts (code-confirmed)

`ui/main_window.py:566–594` discards mappings beyond the new grid capacity without stopping those workers. Lines 442–444 return before submission at 477 when a tile is missing. Expanding again uses the already truncated mapping. A display choice can stop evidence, logging and notifications for still-connected cameras.

**Fix and verify:** Keep a monitored-camera registry independent of tiles. Gate only drawing on visibility. With four cameras, switch 2×2 → 1×1 → 2×2, inject a distinct incident on each hidden feed, and check each is recorded once and all feeds return.

### 03. Scripted and recorded events can trigger real notifications (code-confirmed, conditional)

`app.py:177–190,283–284,342–372` sends simulated events and upload detections through the ordinary database and SMS path. Checking demo mode selects scripted output even when a model loads. `config.py:80` defaults SMS on, and `core/sms_notifier.py:30–38,73–119` has a real Twilio path when configured, despite README line 38 describing a mock. No actual dispatch was observed. The previous desktop launch override is not a permanent safeguard for a separately launched web process.

**Fix and verify:** Default outbound alerts off; prohibit dispatch from demo and replay. Store source type and session ID, isolate demo history, and label simulated results. With a fake notifier assert zero calls for demo and replay, and one eligible live call.

### 04. The wrong image can be saved as evidence (reproduced)

`core/alert_worker.py:46–67,95–99` merges distinct events but keeps one latest frame. Before starting the worker, submitting fire on frame A then knife on frame B for one camera retained both labels with **only frame B**. `core/alert_manager.py:24–41` timestamps processing rather than capture and uses that one image for each event. This matters whenever work is pending.

**Fix and verify:** Queue each retained event with its own immutable frame reference, capture time and frame ID. Delay processing, submit A and B, and compare each saved image and timestamp with its original.

## P1 — reliability, data integrity and operator feedback

### 05. A stale image can still say LIVE (code-confirmed)

`ui/camera_tile.py:131–137,223` turns LIVE on when showing a frame. `ui/main_window.py:500–504` updates descriptive text but not that badge on loss. No matching offline call was found. Analytics-enabled feeds also skip raw display at lines 417–437, so inference failures can freeze the picture while capture continues.

**Fix:** Track capture and inference freshness separately. Show last-frame age, OFFLINE and ANALYSIS UNAVAILABLE in text; dim stale frames. Test a disconnected camera and a failing model separately.

### 06. Failed evidence writes can suppress the entire batch (code-confirmed)

`evidence.py:24–32` raises on failed writes. `core/alert_manager.py:38–60` saves before inserting or notifying. `core/alert_worker.py:96–102` catches at batch level and returns an empty list, even if earlier records succeeded. `ui/main_window.py:479–483` only prints the error. A full disk can therefore hide failures from the operator and skip subsequent events.

**Fix:** Handle each event independently, retain successful results, record evidence failure explicitly when storage permits, and show a persistent fault even when the database is unavailable. Test a failed first and second write in a three-event batch.

### 07. Desktop and web have different fire policies (code-confirmed)

`app.py:192–225,286–333` uses supplemental labels, separate thresholds and fire confirmation. `core/inference_manager.py:141–172` uses tracking, one confidence setting and a generic stabilizer instead. README line 77 should not be interpreted as a desktop guarantee.

**Fix:** Share a policy layer or document deliberate differences. Run synchronized clips with brief flame-like effects, sustained fire and smoke through both paths; compare event timelines and false positives.

### 08. Notification requests are not delivery confirmations (risk)

`core/sms_notifier.py:109–119` dispatches on daemon threads. `core/alert_manager.py:58–60` and `app.py:369–372` do not retain outcomes. Shutdown or network failure can leave an incident without a verifiable notification result.

**Fix:** Persist queued, provider-accepted, failed and, where available, delivered states. Bound concurrency and retries; deduplicate by incident ID. Test offline and shutdown cases with a stub provider.

### 09. The repository tracks a runtime database (verified)

`git ls-files` includes `incidents.db` despite `*.db` in `.gitignore`. The working copy shows a modified database. `database.py:20–36` and `core/camera_db.py:22–26` define incident, camera and source fields. Committing runtime state could disclose operational data. No claim is made about actual record contents or publication.

**Fix:** Back up locally, remove the database from version control without deleting the working copy, and use synthetic fixtures. Review prior commits for unintended operational records before sharing.

### 10. The local build is not reproducible from the current index (verified)

`ui/main_window.py:28` imports `core/alert_worker.py`, which is untracked along with three new test modules. Committing only tracked edits would break startup. `requirements.txt` omits Streamlit and pandas imported at `app.py:9–10` and does not directly declare requests used at `core/sms_notifier.py:6`. Existing installed packages mask this gap.

**Fix:** Include required modules and tests selectively, excluding logs, runtime data and unreviewed weights. Declare desktop, web and development dependencies. From a clean checkout, install each supported profile and smoke-test its entry point.

### 11. Shutdown can stall or finish before workers stop (risk)

`core/camera_worker.py:86–89,142–153` sleeps during reconnect and waits up to five seconds on stop. `ui/main_window.py:549–560,753–774` waits another three seconds per worker sequentially and proceeds even after timeouts. `core/alert_worker.py:73–80` waits without a deadline. These waits occur on the UI shutdown path.

**Fix:** Make reconnect waits interruptible, request all stops before joining, bound capture calls, and keep the UI responsive until workers exit or a fault is shown. Test close during reconnect and slow evidence writes.

### 12. Restart can hide older unresolved incidents (code-confirmed)

`database.py:114–119` loads every matching row. `ui/main_window.py:266–282` then shows only the newest 25 regardless of status and drops the date from timestamps. An open critical event followed by 25 resolved events can disappear from the startup panel, although the row remains stored.

**Fix:** Fetch unresolved incidents separately, page recent history in SQL, and retain dates. Test that exact 26-record sequence across restart.

## P2 — performance, usability and maintenance

### 13. The 30 FPS claim is not an inference guarantee

README line 35 mentions 30 FPS; `config.py:44` sets the default AI target to 8 FPS. `core/inference_manager.py:113–150,273–284` takes only the latest frame and processes cameras serially. Dropping old frames helps latency but can miss short events. No measured throughput is claimed here.

**Fix:** Report capture, display and inference FPS separately. Measure per-camera frame age, drops, GPU memory and 95th-percentile alert latency with 1, 4, 9 and 16 feeds before advertising capacity.

### 14. Model and tracking state accumulate per camera (risk)

`core/inference_manager.py:55–57,80–94,143–159` loads an initial model and then separate models and stabilizers by camera ID. The disconnect path in `ui/main_window.py:506–564` does not release that state. Reusing IDs may inherit tracking history; rotating IDs may increase memory use.

**Fix:** Release per-camera state on the inference thread at session end. Avoid redundant loading while preserving independent trackers. Measure memory over repeated connect/remove cycles and test ID reuse.

### 15. Small status text and a rigid minimum window need testing (design judgment)

`ui/main_window.py:81` sets a 1080×680 minimum and `ui/camera_tile.py:63–65,131–137` sets status text to 9 px. This may clip controls or make faults hard to read at high Windows scaling. This is a code-based concern, not a measured contrast or usability failure.

**Fix:** Use scalable Qt fonts, a collapsible side panel and textual fault states. Test keyboard-only operation, focus visibility and 125–200% scaling on a small display. Prioritize feed identity and fault state over decorative headings.

### 16. Video cleanup is fragile on errors (risk)

`app.py:182,211,279,427,586–592` releases capture on selected paths rather than one encompassing `finally`; temporary file deletion failures are suppressed. Unexpected inference errors may leave retained uploads, particularly if a file handle remains open.

**Fix:** Guarantee release before deletion, report failed cleanup and expire abandoned files. Inject an inference exception mid-upload and check the temporary directory afterward.

## Release checks

1. Block unsupported rules, separate demo/replay, and protect live data before sharing the build.
2. Add regression tests for findings 01–06 and 12. Check evidence contents, not just the number of rows or queued events.
3. Verify a clean installation and exercise restart, camera loss, failed storage and shutdown without sending real messages.
4. Evaluate each supported class on labeled, representative recordings. Publish missed events, false alarms per camera-hour and time to alert. Agree on acceptance criteria before using live alerts operationally.