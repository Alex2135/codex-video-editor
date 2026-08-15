# Quality Gates

Resolve `<skill-root>` to the absolute directory containing `SKILL.md` and `<python>` to the already-selected Python 3.11 or 3.12 executable; command templates below use those placeholders.

Run automated checks and perform editorial review on both preview and master. Treat a passing container probe as necessary but insufficient.

## Classify findings

- Mark a **blocker** when the output cannot be delivered faithfully or reproduced.
- Mark a **warning** when the output remains usable but needs an explicit editorial tradeoff.
- Mark an **observation** when recording a subjective choice without requiring a change.

Use the machine-readable `findings` array for rule identifier, severity, measured value, threshold, range, and remediation. Treat `passed` and `technical_outcome` as the technical gate; `artistic_outcome.status` remains `review_required`. Render the master only after technical preview pass and explicit `rough_cut` approval. Deliver only after the master technical pass and final editorial review.

## Verify provenance and structure

Block delivery when:

- an input is missing or its SHA-256 digest differs from `inputs.json`;
- the owning revision's brief snapshot is missing, differs from `revision.json.brief.sha256`, or is not the brief bound by an approval, render lock, or QC report;
- the canonical `analysis_index` is missing, incomplete, changed from its revision descriptor, or bound to a stale `inputs.json` manifest;
- `narrative.analysis_index_sha256` differs from the current stored index SHA-256, or any narrative evidence item omits/changes its indexed `candidate_id` or falls outside that candidate's semantic usable range;
- the registered timeline, input references/hashes, or any content-bound approval does not match the current revision;
- the canonical render lock is missing, incomplete, or stale against the output, timeline, revision brief, toolchain, input manifest, registered source map, or render implementation;
- master QC is missing, malformed, failing, or bound to any earlier master, render lock, timeline, or brief;
- the master editorial review is missing, malformed, stale, says `changes_requested`, or binds any earlier master, QC report, render lock, brief, timeline, input manifest, source map, or toolchain;
- `narrative`, `storyboard`, or `rough_cut` approval is missing, invalidated, or bound to another digest when required for the attempted lifecycle step;
- FFmpeg reports a decode or encode error;
- the output lacks one H.264 video stream or the intended AAC audio stream;
- output duration differs from the timeline by more than one output frame;
- a video's source/output durations do not match its approved reduced rational speed within one output frame, or the timeline speed differs from the storyboard;
- the video delivery interval contains an unplanned gap or overlap;
- audio/video start alignment or end drift exceeds `50` milliseconds;
- the output exceeds the v1 limit of 90 seconds; treat a mismatch from the approved target duration as an editorial blocker even when it remains below the hard maximum.

Require exactly one H.264 video stream and one AAC audio stream, SDR signaling, constant target FPS, `yuv420p`, square pixels, and 48 kHz stereo audio. Match master dimensions to the owning revision brief; previews use the same aspect ratio with a 1280-pixel maximum long edge. The brief validator limits every output to a 1920-pixel long edge and 1080-pixel short edge. Block HDR signaling or any v1 profile violation instead of silently tone-mapping or accepting it.

## Verify picture

Run black-frame, freeze-frame, and decode continuity detection over the complete output. Use these defaults unless an explicitly approved QC configuration sets stricter thresholds:

- block any detected black interval longer than `0.50` seconds;
- warn on a freeze longer than `1.50` seconds and block it when longer than `2.0` seconds;

During editorial review, reject an unintended blank first or last frame and an unsafe crop that removes required content. Warn on conspicuous adjacent exposure, white-balance, sharpness, or resolution mismatch; the automated checks do not assess those semantics.

Inspect representative frames immediately before and after every cut. Check action completeness, subject continuity, motion direction, crop stability, flashes, accidental jump cuts, and whether the cut lands on its intended normal, accent, or story boundary.

## Verify sound

Measure the complete mix with FFmpeg loudness analysis. Use the brief's delivery target; otherwise target `-14 LUFS` integrated with a tolerance of `±1 LU` and true peak at or below `-1 dBTP` for the v1 web/social master.

Block a missing/malformed required stream, loudness outside `±1 LU`, true peak above target, unexpected interior silence longer than `2.0` seconds, and detected cuts inside transcript words. Warn on unexpected interior silence longer than `0.50` seconds. Exempt only a fully covered range declared in `timeline.json` as `intentional_silence_ranges` with a non-empty reason. Treat clipping and abrupt discontinuities as editorial listening checks because v1 QC does not detect them separately.

For supplied voiceover:

- preserve approved phrase order and duration;
- block a cut through a protected speech interval;
- keep music ducked enough for intelligibility and use click-free ramps;
- listen to every voiceover entry, exit, and edit boundary;
- mark semantic continuity unverified when reliable local timestamped ASR and listening review are unavailable.

For selective ambience and effects, inspect every entry and exit, use short fades, reject unapproved speech leakage, and avoid phase or level jumps. Prefer muting problematic ambience to breaking a continuous music bed.

## Verify editorial alignment

Compare the complete preview with `narrative.json` and `storyboard.json`. Block when a required beat or mandatory moment is absent, duplicated, reordered, or mapped to the wrong source range. Block an unexplained shot not present in the approved storyboard.

Review the assembled video at normal player playback from start to finish. For every intentionally sped clip, confirm that its visible storyboard ratio produces the approved action and does not create distracting cadence. Then inspect all flagged transitions and audio boundaries closely. Check that:

- the opening establishes the intended subject or question;
- development changes information or energy instead of merely changing pictures;
- the ending resolves the approved idea;
- shot durations support the requested pace and remain readable;
- repeated subjects, locations, scales, and motions feel intentional;
- music accents support rather than dictate the narrative;
- transitions remain simple, consistent, and motivated;
- the mix preserves the intended hierarchy among music, voiceover, ambience, and effects.

Treat artistic preference as an approval decision, not an automated truth. Record timestamped alternatives for disputed moments and create a new revision after any change to an approved storyboard.

## Verify reproducibility

Run `<python> "<skill-root>/scripts/project.py" verify <project>` before handoff. Require matching revision-brief, source, and registered JSON artifact hashes, canonical `revision.json.artifacts.analysis_index` provenance, the narrative's exact top-level index digest, and valid `(input_id, candidate_id)` evidence ranges. Confirm that preview QC validated its exact render-lock digest and that rough-cut approval binds the preview, timeline, render lock, and QC report. Confirm that the master render lock binds the timeline, owning revision brief, toolchain lock, input manifest and source hashes, implementation, and FFmpeg version. Do not promise byte-identical output across different FFmpeg builds.

Require explicit digest-bound `rough_cut` approval of the preview, timeline, preview render lock, and preview QC after the technical pass and artistic review. After passing master QC, record the user's final visual/audio decision with `project.py editorial-review`, then run `project.py delivery-ready`. Release only when it returns `ready: true`; it revalidates the current master bytes, master render lock, master QC, revision brief, timeline, input manifest, source map, toolchain, and approved review. A `changes_requested` record is valid evidence but requires a child revision. Editorial review is not a fourth render gate. Deliver the master path, owning revision, duration, stream format, output SHA-256 digest, toolchain-lock digest, render-lock path, QC-report path, editorial-review path and digest, remaining findings, and any checks that degraded because optional local capabilities were unavailable.
