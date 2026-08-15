# Local reference-evaluation fixture

This directory is reserved for an optional, local-only reconstruction benchmark. Media files are ignored by Git and are never published.

Expected local files:

```text
data/
├── source_1.mp4
├── source_2.mp4
├── source_3.mp4
└── target.mp4
```

`source_*.mp4` are the only editor inputs. Their numeric order is an ordering constraint. `target.mp4` is held-out ground truth: editing, narrative selection, storyboard generation, and rendering must not read it. Only the evaluation harness may inspect it after a candidate render exists.

Evaluate in two stages:

1. render and score the first 15 seconds;
2. extend through a new immutable revision and score the first 30 seconds without changing the 15-second revision.

The evaluator reports video and audio coverage separately. Missing source footage or a missing soundtrack is a benchmark coverage failure, not permission to copy media from `target.mp4`, synthesize filler, freeze frames, or hide the gap.

## Score an immutable candidate

Install the pinned `analysis` extras first so local NumPy and OpenCV are available. Resolve `<python>` and `<skill-root>` as described in the root skill instructions. Run evaluation only after the candidate revision already exists.

Candidate scoring is the public benchmark workflow. It requires the exact completed `render-lock.json` produced with the candidate; the evaluator rejects a missing, incomplete, stale, copied, or path-mismatched lock before decoding the held-out target. It also binds the report to the candidate SHA-256, owning revision manifest, and verified parent lineage.

```bash
<python> <skill-root>/tools/evaluate_reference.py score \
  --candidate /absolute/project/revisions/r0001/preview.mp4 \
  --target <skill-root>/data/target.mp4 \
  --render-lock /absolute/project/renders/r0001/preview/render-lock.json \
  --prefix-seconds 15 \
  --run-id fixture-15-r0001 \
  --output /absolute/path/to/score-15.json
```

Use `--prefix-seconds 30` with the completed render lock from the child revision for the second stage. No other prefix is accepted. Each output path is reserved with exclusive creation before target scoring begins. Existing reports are never overwritten, so use one deliberate run ID and a new destination for each authorized evaluation. The score report keeps video and audio metrics separate.

Candidate and target must be different files: filesystem aliases and equal SHA-256 digests are rejected. Both are fully decoded, with candidate provenance, duration, and full decode validated before the target is opened by FFprobe or FFmpeg.

## Unsafe maintainer-only source diagnostic

Source coverage is not part of the public scoring workflow. It compares the target to source material and is therefore disabled unless a maintainer explicitly supplies `--unsafe-maintainer-source-audit`. Its result must never inform narrative, storyboard, timing, or edit decisions.

```bash
<python> <skill-root>/tools/evaluate_reference.py coverage \
  --target <skill-root>/data/target.mp4 \
  --source <skill-root>/data/source_1.mp4 \
  --source <skill-root>/data/source_2.mp4 \
  --source <skill-root>/data/source_3.mp4 \
  --prefix-seconds 15 \
  --run-id maintainer-coverage-15 \
  --unsafe-maintainer-source-audit \
  --output /absolute/path/to/coverage-15.json
```

The diagnostic rejects target/source aliases and equal file digests. Its schema-versioned output contains only target/source-set hashes, aggregate supported and unsupported sample counts, the aggregate coverage ratio, and merged unsupported **target** ranges. Internal nearest-frame associations are discarded. No source timestamps, per-frame evidence, target-to-source mappings, alignments, or edit decisions are emitted.

The tool uses only local FFmpeg, FFprobe, OpenCV, and NumPy. Both modes write only the exclusively created JSON report. They never emit media, a timeline, a storyboard, or an EDL, and every report records `target_used_for_editing: false`.
