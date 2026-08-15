# Artifact Contract

Treat the project directory as the durable editing record. Use the bundled scripts as the schema authority and avoid hand-editing lifecycle fields.

Resolve `<skill-root>` to the absolute directory containing `SKILL.md`, and resolve `<python>` once to an existing Python 3.11 or 3.12 executable. All command templates below use those two literal placeholders; bundled paths are never relative to the caller's working directory.

## Preserve this layout

```text
<project>/
├── project.json
├── brief.json
├── inputs.json
├── toolchain-lock.json
├── cache/
│   ├── analysis/
│   │   └── <content-addressed analysis>/
│   └── indexes/
│       └── <combined-analysis-digest>.json
├── revisions/
│   └── r0001/
│       ├── revision.json
│       ├── brief.json
│       ├── analysis-index.json
│       ├── narrative.json
│       ├── storyboard.json
│       ├── timeline.json
│       ├── approvals.jsonl
│       ├── preview.mp4
│       └── master.mp4
└── renders/
    └── r0001/
        ├── preview/
        └── master/
            └── editorial-review.json
```

Keep revision identifiers zero-padded and monotonic. Keep heavyweight machine-analysis data in the content-addressed cache outside revisions; each per-input cache key includes source content, analysis configuration, and relevant local-model identity. Store only the validated combined `analysis_index` artifact in each revision so its selected registered inputs and semantic decisions remain approval-bound. Treat `revisions/<revision>/preview.mp4` and `master.mp4` as deliverables, and `renders/<revision>/<profile>/` as render/QC metadata.

## Record project-wide state

### `project.json`

Record the schema and skill versions, stable project identifier, creation time, current revision, and project-relative locations. Update it only through `scripts/project.py`.

### Project-root `brief.json` and revision brief snapshots

Record the agreed creative and delivery constraints. Project initialization deliberately uses strict preflight validation and writes identical canonical bytes to project-root `brief.json` and `revisions/r0001/brief.json`. The revision snapshot is authoritative and `revision.json.brief` binds its path and SHA-256. Project-root `brief.json` remains a read-only compatibility fallback for revisions created by older versions; never edit it to revise current work.

Create a child with `new-revision --brief <complete-brief.json>` when aspect ratio, resolution, FPS, duration, or another brief choice changes. Without `--brief`, copy the parent's effective brief bytes exactly. A legacy parent without a brief descriptor resolves project-root `brief.json`, and its child materializes those bytes as a revision snapshot. Supply `audience`, `tone`, `ordering_constraints`, a `deliverable` containing `target_duration_us`, `width`, `height`, `aspect_ratio`, and `fps`, and `moments.required` plus `moments.forbidden`. The validator still normalizes documented values such as a 90-second maximum, 48 kHz audio, dynamic pacing, cuts, `-14 LUFS`, and `-1 dBTP`.

- idea, audience, tone, optional intended feeling, and ordered high-level plot;
- integer-microsecond target and maximum duration, with a hard v1 maximum of `90000000`;
- width, height, and FPS string, constrained to a 1920-pixel long edge, 1080-pixel short edge, constant frame rate, and `audio_hz: 48000`;
- pacing in `slow|medium|fast|dynamic` and transition preference in `cuts|subtle|mixed`;
- required, optional, and forbidden moments, plus explicit ordering constraints;
- audio priority, `target_lufs`, and `true_peak_dbtp`;
- unresolved choices that must block planning.

Keep `idea` non-empty, `plot` as a non-empty ordered string array, and `unresolved_choices` as a string array. Do not copy assumptions from chat without exposing them in this artifact.

### `inputs.json`

Register each source by stable `input_id`, project-relative or absolute local `reference`, `kind`, `size_bytes`, SHA-256 digest, and probe summary. Unless supplied `--probe-json` is explicitly used, `add-input` invokes local FFprobe, verifies that the declared media kind exists, records duration and stream counts, and rejects HDR or more than two audio channels. Use `--ffprobe <executable>` when the preflighted binary is not available as `ffprobe` on `PATH`. Require `audio_role` in `music|voiceover|ambience|sfx` for audio inputs. Every video registration requires `--source-audio <mute|candidate|required>` and persists that value only as canonical `source_audio`; never persist the legacy name `source_audio_policy`. When probe metadata reports zero audio streams, registration rejects `required`. Source sound enters the render only through an explicit ambience clip referencing the same video `input_id`, and timeline validation rejects video-backed ambience when the probe reports no source audio stream. It requires at least one such clip for `required`, permits one for `candidate`, and rejects one for `mute`.

Reject a registration set whose known probed durations total more than 30 minutes. The analyzer independently enforces the 30-minute total and rejects HDR and audio with more than two channels by default; do not use `--allow-unsupported` in a deliverable v1 workflow. Keep media in place and store only its reference and digest.

Treat input references as pointers, not managed copies. Refuse to resume when a referenced file is missing or its current digest differs. Register the changed file as a new input rather than silently replacing history.

### `toolchain-lock.json`

Satisfy the validated minimum: `schema_version`, `skill_version`, `platform` object, `python` object, and `settings` object. The JSON emitted by `scripts/doctor.py --json` has this shape and can be passed directly to project initialization as `--toolchain-lock`. It also records exact FFmpeg/FFprobe paths and versions, required filters and encoders, pinned optional-package status, download policy, and warnings. Add result-affecting local-model identity and analysis/render settings when those choices are made.

Never install a dependency, contact an API, or download a model while creating the lock. Pass `--transcript-model` only an already-existing faster-whisper base-model directory; the analyzer enforces local-only CPU/int8 loading.

Optionally validate ASR capacity once per intended machine/model combination from an activated supported environment with `<python> "<skill-root>/tools/profile_asr.py" --model-dir <local-base> --audio <representative>`. This manual command loads only an already-local base model, uses CPU/int8 and batch size one, performs one representative transcription, and reports peak process RSS. Accept only `profile: "faster-whisper-base-cpu-int8-batch-1"`, `downloads_performed: false`, `passed: true`, and `peak_rss_bytes` strictly below `2000000000`. Do not run this resource-heavy acceptance check in normal CI, routine project initialization, or ordinary editing.

## Preserve content-addressed analysis

Run analysis against an initialized project, never an unregistered path. Derive each `cache/analysis/<key>/` entry from the registered source SHA-256 digest plus the analyzer signature, which includes schema/version, segmentation settings, signal-scan policy, maximum sample frames, and local transcript-model identity. Store per-source `analysis.json`, extracted frames, and deterministic batched `contact-sheets/contact-sheet-<page>.jpg` pages there. Each page contains at most 20 evidence frames, and `analysis.json` records the page-to-frame mapping. By default, store the immutable combined run artifact at `cache/indexes/<content-hash>.json`; `--output` may select another non-conflicting path, with a relative path resolved beneath the project.

Keep machine facts separate from Codex interpretations. Every per-source result carries its registered `input_id`. The analyzer creates beat maps for selected registered music inputs. For each selected transcription input, it writes `transcript.json` in that source's cache entry. In the combined index it returns a relocatable, project-relative `transcript_path` shaped `cache/analysis/<cache-key>/transcript.json`; never convert it to an absolute workspace path. Mark fixed six-second segmentation, deterministic BPM grid, or missing transcription whenever the optional capability is unavailable or mismatched. Reuse only an exact signature match; use `--refresh` only when intentionally invalidating valid cached analysis. Transcription requires both an explicit local model directory and one or more selected `--transcribe-input-id` values.

An analysis run without `--semantic-annotations` writes an immutable combined index whose `semantic_annotations.status` is `pending`, whose `machine_analysis_sha256` binds the exact machine evidence, and whose annotations array is empty. Inspect that index and create a separate draft containing `schema_version: "1.0"`, the same `machine_analysis_sha256`, and exactly one annotation for every analyzed video candidate. Each annotation must contain only and all of: `input_id`, `candidate_id`, non-empty subject, action, place, mood, camera behavior, unique continuity anchors, a positive in-candidate usable range in integer microseconds, confidence from zero to one, and one or more unique sampled `evidence_timecodes_us`. Then rerun the same command with `--semantic-annotations <draft.json>`. The analyzer rejects missing, duplicate, unknown, out-of-range, or unsampled evidence and writes semantic status `complete` only after full coverage.

Use this exact semantic-draft shape, repeating the annotation object once for every `(input_id, candidate_id)` in the pending index. Replace the digest and every value from indexed evidence; do not add fields:

```json
{
  "schema_version": "1.0",
  "machine_analysis_sha256": "<64-lowercase-hex-from-pending-index>",
  "annotations": [
    {
      "input_id": "clip-01",
      "candidate_id": "clip-01-c0001",
      "subject": "traveler",
      "action": "walks into the station",
      "place": "railway platform",
      "mood": "anticipatory",
      "camera_behavior": "handheld forward movement",
      "continuity_anchors": ["blue backpack", "platform sign"],
      "usable_source_start_us": 1000000,
      "usable_source_duration_us": 2500000,
      "confidence": 0.9,
      "evidence_timecodes_us": [1000000, 2250000, 3500000]
    }
  ]
}
```

Before narrative work, register the completed combined index as the current revision's canonical `analysis_index` artifact with `project.py put-artifact`; `analysis-index` is an accepted CLI alias. Registration verifies current source files, the exact current `inputs.json` digest, registered source hashes, content-addressed cache keys, machine-analysis binding, complete semantic coverage, candidate bounds, and sampled evidence. It then canonicalizes the JSON, writes `revisions/<revision>/analysis-index.json`, and records `revision.json.artifacts.analysis_index` with that path and stored-file SHA-256. Use the returned descriptor SHA-256 for narrative binding. Do not substitute the nested `semantic_annotations.machine_analysis_sha256`, which binds only the stable machine-analysis projection.

Treat pending, invalid, or unregistered analysis as a planning blocker. Register every intended source before analysis: changing `inputs.json` makes its prior `input_manifest_sha256` stale, invalidates the bound narrative provenance, and makes dependent approval status non-current. A child revision carries a still-valid revision-neutral `analysis_index` byte-for-byte unless `--no-carry-forward` is used.

## Version editorial decisions

### `revision.json`

Record `schema_version`, revision and parent identifiers, creation time, `change_request`, status `draft|locked`, an immutable `brief` descriptor containing `path: "brief.json"` plus its SHA-256, and an artifact descriptor map containing revision-relative path and SHA-256. Use `analysis_index` as the descriptor-map key even though its file is `analysis-index.json`. Rough-cut approval locks the revision. Create a child revision before changing approved work. Parent brief, artifacts, approvals, and render metadata remain untouched; the child brief either carries byte-for-byte or comes from the complete `--brief` override. A valid analysis index carries byte-for-byte, while carried narrative, storyboard, and timeline JSON is rebound to the child revision, revalidated against the child's brief, and rehashed. The carried narrative retains the carried index's SHA-256. Approvals and renders never carry forward.

### `narrative.json`

Use `schema_version: "1.0"`, the owning `revision`, top-level `analysis_index_sha256`, `selected_alternative_id`, and at least two complete `alternatives`. Set `analysis_index_sha256` to the SHA-256 in the current `revision.json.artifacts.analysis_index` descriptor. Give every alternative a unique `alternative_id`, title, summary, and one or more ordered beats. Give every beat a unique `beat_id`, purpose, contiguous `start_us` and `duration_us`, `duration_range_us` containing `min_us` and `max_us`, emotional energy, audio treatment, and at least one footage-grounded evidence object containing the exact indexed `input_id`, required `candidate_id`, `source_start_us`, and `source_duration_us`. Candidate identity is the `(input_id, candidate_id)` pair. Every evidence range must stay within both the registered/probed source and that candidate's validated semantic usable range. Each alternative must start at zero and end exactly at the brief's target duration. Keep approval state outside the narrative.

Narrative storage refuses a missing or incomplete current index, a mismatched `analysis_index_sha256`, an unknown candidate, an out-of-range evidence trim, a changed source file, or a stale input-manifest binding. If an unapproved index is replaced, replace any already-stored narrative with one bound to its new descriptor before approval.

### `storyboard.json`

Use `schema_version: "1.0"`, title, summary, integer `target_duration_us`, contiguous beats, and contiguous cards. Give every beat `beat_id`, `start_us`, `duration_us`, pace, title, and intent. Give every card `card_id`, `beat_id`, `input_id`, `source_start_us`, independent positive integer `source_duration_us` and `output_duration_us`, `output_start_us`, reduced rational `speed: {"num": <integer>, "den": <integer>}`, crop policy, transition, integer `transition_duration_us`, audio treatment, semantic rationale, at least one evidence frame, and zero or more alternates. Playback speed means source time divided by output time; require `1/4 <= num/den <= 8` and require the two durations to agree with that ratio within one approved output frame. Omitted speed remains a legacy alias for `1/1`, but normalized artifacts always materialize it. Cuts require zero transition duration; fades and dissolves require a positive duration shorter than the card's output duration. Account for that transition overlap when setting the next card's output start. Never embed `approvals`.

Use `scripts/storyboard.py` to normalize accepted edge aliases into the canonical microsecond names and create review HTML. Pass `--fps <approved-fps>` so ratio consistency uses the brief's one-frame tolerance. The review displays every card's rational speed. The normalized review artifact omits lifecycle state. `put-artifact` requires current narrative approval, accepts an omitted or matching top-level `revision`, persists the owning revision, verifies the brief target duration and FPS timing tolerance, requires exactly the selected narrative's beat identifiers and timings, and resolves every selected and alternate `input_id`, source range, and evidence timestamp against `inputs.json`. Storyboard approval therefore binds speed alongside every other edit decision.

Start a storyboard draft from this canonical three-second shape, changing the target and repeating contiguous beats/cards to match the approved narrative. `pace` is `slow|medium|fast|accent`; `crop_policy` is `fit|fill|letterbox|pillarbox`; `transition` is `cut|fade|dissolve`. Evidence uses `image` plus integer `source_time_us`, not `evidence_frames`. Include at least one alternate wherever indexed footage offers one:

```json
{
  "schema_version": "1.0",
  "title": "Arrival",
  "summary": "A quiet arrival that builds to connection.",
  "target_duration_us": 3000000,
  "beats": [
    {
      "beat_id": "arrival",
      "title": "Arrival",
      "intent": "Establish place and forward movement",
      "start_us": 0,
      "duration_us": 3000000,
      "pace": "medium"
    }
  ],
  "cards": [
    {
      "card_id": "card-001",
      "beat_id": "arrival",
      "input_id": "clip-01",
      "source_start_us": 1000000,
      "source_duration_us": 3000000,
      "output_start_us": 0,
      "output_duration_us": 3000000,
      "speed": {"num": 1, "den": 1},
      "crop_policy": "fill",
      "transition": "cut",
      "transition_duration_us": 0,
      "audio_treatment": "music with selected natural sound",
      "caption": "",
      "semantic_rationale": "The complete arrival action supports the selected beat.",
      "evidence": [
        {
          "image": "cache/analysis/<cache-key>/frames/frame.jpg",
          "source_time_us": 1000000,
          "label": "arrival begins"
        }
      ],
      "alternates": [
        {
          "alternate_id": "alt-001",
          "input_id": "clip-02",
          "source_start_us": 500000,
          "source_duration_us": 3000000,
          "caption": "",
          "semantic_rationale": "A wider but less intimate arrival angle.",
          "evidence": [
            {
              "image": "cache/analysis/<other-cache-key>/frames/frame.jpg",
              "source_time_us": 500000,
              "label": "wide arrival"
            }
          ]
        }
      ]
    }
  ]
}
```

### `timeline.json`

Use `schema_version: "1.0"`, `time_unit: "microseconds"`, and the owning `revision`. Store independent `tracks` with `kind` limited to `video`, `music`, `voiceover`, `ambience`, or `sfx`. Use integers for every field ending in `_us`.

Give every track a unique `id` and `clips` array. Give every clip a unique `id`, `input_id`, `source_start_us`, `source_duration_us`, and `timeline_start_us`. Additionally, give every video clip independent `output_duration_us` and reduced rational `speed` copied exactly from its storyboard card. A video clip's `id` must equal its storyboard `card_id`, or it must carry that value as `storyboard_card_id`. Never put `path` or `source_path` in a timeline. Accept constant video speed only in the inclusive `1/4..8/1` range and require source/output durations to agree within one output frame. Legacy video clips that omit both fields normalize to `speed: {"num": 1, "den": 1}` and `output_duration_us == source_duration_us`; a non-1× speed without explicit output duration is invalid. Video transitions use `transition_out.type` in `cut|fade|dissolve` with integer `duration_us` measured on the output timeline. Audio clips remain independent, are never time-stretched by video speed, and may define gain and fade values; keep ambience fades between 50000 and 100000 microseconds. Copy the analyzer-returned project-relative `transcript_path` unchanged onto each transcribed audio or video-backed ambience clip whose trims need word-boundary protection. QC resolves a relative transcript path against the project root.

Require exactly one non-empty, contiguous video track starting at zero; advance it by output duration and account for declared transition overlap. Check registered source bounds with source duration. Timeline storage requires current storyboard approval and one video clip per storyboard card in the same order, with identical `input_id`, source start, source duration, output duration, speed, output start, card linkage, transition type, and transition duration. Match video clips to video inputs, music/voiceover/SFX tracks to same-role audio inputs, and ambience to video or same-role audio. Enforce each selected video's registered `source_audio`: `required` needs at least one independent ambience clip with that video `input_id`, `mute` forbids one, and `candidate` leaves the choice to the approved edit. Video-track selection alone never includes or transforms embedded source audio. Allow audio overlaps only when intentional. Put optional mix loudness targets and justified `intentional_silence_ranges` in the timeline or its `mix` object. Never encode approval state inside the timeline.

### `approvals.jsonl`

Append one JSON object per decision. Record `approval_id`, revision, gate, decision, actor, `recorded_at`, artifact type, primary SHA-256, the owning revision's `brief_sha256`, complete `artifact_hashes`, optional artifact paths, and note. Accept only an approval bound to the current content and exact revision brief. Append invalidations; never rewrite or remove prior decisions.

Use the exact gate identifiers `narrative`, `storyboard`, and `rough_cut`. Narrative approval requires a registered narrative artifact and revalidates its hash, the exact current complete `analysis_index`, its top-level digest binding, every candidate/range reference, and the current input manifest. The approval record's primary artifact is the narrative, while current-status evaluation repeats those provenance checks; stale analysis therefore makes narrative approval non-current. Storyboard and rough-cut status recursively require current narrative approval, so that staleness propagates to both downstream gates. After a narrative has ever been approved in a revision, replacing either that narrative or its `analysis_index` is refused even after invalidation; create a child revision. Storyboard approval also requires current narrative approval. Rough-cut approval requires both prior gates plus a technically passing preview QC report, validates the complete current preview render-lock provenance, and binds four hashes: `preview`, `timeline`, `render_lock`, and `qc_report`. Rough-cut approval locks the revision. A changed timeline, preview, render lock, or QC report makes that approval non-current and therefore blocks master eligibility. Use `invalidate` for append-only cascading invalidation, then create a new revision to change approved artifacts.

## Record renders and QC

Store preview/master MP4 files in `revisions/<revision>/`. Store `filtergraph.txt`, `ffmpeg.log`, and `render-lock.json` in `renders/<revision>/<profile>/`. The render lock records profile, output, exact arguments, filtergraph path, loudness measurement, revision brief path and hash, timeline hash, toolchain hash, input-manifest path and hash, the complete registered source-hash map, render-implementation hash, FFmpeg version, timestamps, and output hash. Rendering refuses to overwrite an existing output.

Store `qc.json`, `cut-review.html`, and cut-review images in `renders/<revision>/<profile>/`. Before decoding or reusing cached results, QC requires the canonical completed render lock and proves that its output, timeline, revision brief, toolchain, input manifest, source map, and implementation hashes all match current files. QC reports hash the render, timeline, render lock, brief, and effective QC configuration; report checks, findings, measurements, anomalies, technical outcome, provenance summary, and a separate artistic `review_required` state. A missing or stale render lock is a QC execution error, not an artistic warning. Supply threshold overrides with `<python> "<skill-root>/scripts/qc.py" ... --config <qc-config.json>` only when the brief explicitly requires them.

`project.py verify` does not require render bundles for draft revisions. If any canonical preview or master output, render lock, or QC report exists, however, it requires the complete three-file bundle and validates every content binding. It also validates any existing editorial review against a passing current master bundle; an internally valid `changes_requested` review keeps the project reproducible while remaining ineligible for delivery.

After the user visually and audibly reviews the encoded master, record `renders/<revision>/master/editorial-review.json` only through `project.py editorial-review`. The strict record contains `schema_version: "1.0"`, `revision`, `profile: "master"`, non-empty `actor`, UTC `recorded_at`, `decision: "approved"|"changes_requested"`, and canonical paths plus current SHA-256 digests for the master, master render lock, master QC, revision brief, timeline, input manifest, and toolchain lock. It also binds the complete current `source_sha256` map. Its `findings` array contains only objects with integer `time_us`, `severity: "blocker"|"warning"|"observation"`, and non-empty `note`; an `approved` review cannot retain a blocker finding.

The recorder first revalidates all three existing approval gates, the completed master render-lock provenance, and passing current master QC. It refuses to overwrite an existing review. Run `project.py delivery-ready` after recording; delivery is ready only for an `approved` review whose master, QC, render lock, brief, timeline, inputs, sources, toolchain, and implementation still match current bytes. A `changes_requested` review is valid historical evidence but blocks delivery and starts a new revision. This review is not a fourth render-authority gate.

## Use lifecycle commands

- Initialize: `<python> "<skill-root>/scripts/project.py" init <project> --brief <brief.json> [--toolchain-lock <lock.json>] [--project-id <id>] [--skill-version <version>]`.
- Register video: `<python> "<skill-root>/scripts/project.py" add-input <project> <source> --kind video --source-audio <mute|candidate|required> [--input-id <id>] [--probe-json <probe.json>] [--ffprobe <executable>]`.
- Register audio: `<python> "<skill-root>/scripts/project.py" add-input <project> <source> --kind audio --audio-role <music|voiceover|ambience|sfx> [--input-id <id>] [--probe-json <probe.json>] [--ffprobe <executable>]`.
- Create revision: `<python> "<skill-root>/scripts/project.py" new-revision <project> --change-request <reason> [--parent <revision>] [--brief <complete-brief.json>] [--no-carry-forward]`.
- Store JSON: `<python> "<skill-root>/scripts/project.py" put-artifact <project> --revision <revision> --artifact-type <analysis_index|narrative|storyboard|timeline> --file <artifact.json>`. The CLI accepts `analysis-index` as an alias for canonical `analysis_index`.
- Approve: `<python> "<skill-root>/scripts/project.py" approve <project> --revision <revision> --gate <narrative|storyboard|rough_cut> --actor <actor> [--note <note>] [--artifact <path>] [--qc-report <path>]`.
- Invalidate: `<python> "<skill-root>/scripts/project.py" invalidate <project> --revision <revision> --gate <narrative|storyboard|rough_cut> --actor <actor> --note <reason> [--no-cascade]`.
- Inspect: `<python> "<skill-root>/scripts/project.py" status <project> [--revision <revision>]`.
- Record master review: `<python> "<skill-root>/scripts/project.py" editorial-review <project> --revision <revision> --actor <actor> --decision <approved|changes_requested> [--findings <findings.json>]` where the optional file is a JSON object containing a `findings` array.
- Check delivery: `<python> "<skill-root>/scripts/project.py" delivery-ready <project> [--revision <revision>]`; exit status `0` means ready and `3` means incomplete, stale, failed, or changes requested.
- Verify: `<python> "<skill-root>/scripts/project.py" verify <project>`.

## Use media commands

- Preflight: `<python> "<skill-root>/scripts/doctor.py" --json`.
- Analyze: `<python> "<skill-root>/scripts/analyze.py" <project> [--input-id <id>]... [--output <analysis.json>] [--transcript-model <local-base-model-directory> --transcribe-input-id <id>]... [--max-sample-frames <count>] [--semantic-annotations <draft.json>]`.
- Profile optional ASR manually: `<python> "<skill-root>/tools/profile_asr.py" --model-dir <local-base> --audio <representative> [--limit-bytes <bytes>]`.
- Generate no-download smoke fixtures: `<python> "<skill-root>/tools/generate_fixtures.py" <empty-output-dir> [--ffmpeg <executable>]`.
- Review storyboard: `<python> "<skill-root>/scripts/storyboard.py" <storyboard-draft.json> --output <storyboard.html> --fps <approved-fps> [--asset-root <root>] [--normalized-output <storyboard.json>]`.
- Render: `<python> "<skill-root>/scripts/render.py" <project> --revision <revision> --profile <preview|master> [--dry-run]`.
- QC: `<python> "<skill-root>/scripts/qc.py" <project> --revision <revision> --profile <preview|master> [--config <qc-config.json>] [--no-cut-review]`.

Inspect each command's `--help` for arguments. Do not guess paths or bypass validation when a command rejects an artifact.
