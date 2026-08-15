# Editorial Heuristics

Use these heuristics to turn sampled footage into an explainable montage. Preserve user judgment at the narrative and storyboard gates.

## Analyze in passes

1. Probe every stream before extracting frames. Record duration, frame rate, dimensions, rotation, time base, audio layout, and decode failures.
2. Detect scene boundaries when available. Subdivide long detected shots into manageable regions so a single keyframe cannot hide later action.
3. Sample the start, middle, and end of each candidate as a temporal strip. Respect the analyzer's per-source frame cap, then rerun with a higher `--max-sample-frames` or narrower source set only when long, ambiguous, or shortlisted regions need denser evidence.
4. Annotate each candidate once rather than describing each frame independently. Record subject, action, place, mood, camera behavior, continuity anchors, the safe usable range, confidence, and the exact sampled evidence timecodes supporting the description.
5. Require the complete semantic annotation artifact to bind the exact machine-analysis digest. Register that index as canonical artifact kind `analysis_index`, retain its stored descriptor SHA-256, and reinspect only ambiguous or shortlisted moments at frame-level precision. Regenerate and reregister the bound annotations if machine analysis changes.

Describe only observable evidence. Put subject, action, place, mood, camera behavior, continuity anchors, usable range, confidence, and sampled evidence timecodes in the strict semantic annotation. Read composition, shot scale, visual quality, and source-audio condition from the machine evidence when ranking candidates; do not add unrecognized fields to the annotation draft. Flag uncertainty with lower confidence and literal wording instead of inventing context.

Mark candidates unusable when black overlap exceeds 0.50 seconds. Flag freeze overlap above 1.50 seconds and silence overlap above 0.50 seconds for review; final blocking depends on the assembled timeline and QC. Use Codex review to catch shake, obstruction, accidental starts/stops, and other visual problems not detected by the scripts. Preserve a required but flawed moment as a surfaced tradeoff; never discard it silently.

## Design the narrative before editing

Translate the brief into a beginning, development, and resolution or another explicitly requested shape. Put the registered index descriptor SHA-256 in the narrative's top-level `analysis_index_sha256`; do not use its nested machine-analysis digest. Create ordered beats with purpose, a minimum/maximum duration budget, chosen start and duration, emotional energy, audio treatment, and footage-grounded evidence keyed by the exact `(input_id, candidate_id)` from the index. Keep every evidence source range inside that candidate's semantic usable range. Name required and optional moment coverage explicitly in the beat purpose because v1 does not persist a separate narrative tag field.

Offer at least two materially different, fully implementable narrative alternatives. Recommend one and explain the tradeoff in plain language. Record the choice as `selected_alternative_id`, and require explicit approval of its beat order and timing before choosing exact trims.

Keep each required moment exactly once unless repetition is part of the approved idea. Detect impossible coverage before storyboard work and ask whether to change duration, remove a requirement, or accept a weaker shot.

## Build the timing grid

Analyze the supplied music locally for duration, onset strength, tempo, beat timestamps, and normalized beat energy. Treat the analyzer's confidence as editorial evidence, not proof. Accept it for precise beat snapping only after confirming at least eight useful beats, stable spacing, and plausible alignment on the audio. A `fallback_grid` has confidence zero and supplies deterministic pacing only; never present it as detected rhythm.

When confidence is adequate, snap narrative boundaries to strong beats within half a beat and no more than ten percent of the approved beat duration. Start with these shot lengths:

- slow: eight beats;
- medium: four beats;
- fast: two beats;
- accent: one beat only when it remains at least `0.65` seconds; otherwise use two.

Merge a final remainder shorter than `0.65` seconds into the preceding shot. When beat confidence is inadequate or librosa is unavailable, use seconds-based pacing: slow `3–5` seconds, medium `1.5–3` seconds, and fast `0.65–1.5` seconds. Snap only to a nearby strong onset within `150` milliseconds.

Mark boundaries as normal, accent, or story boundary. Favor visual continuity at normal cuts and intentional contrast at accents or story changes.

## Generate candidates

Assign each indexed moment to a narrative beat as primary, secondary, bridge, or reject. Generate up to three trim variants for each eligible moment:

- center one on the preferred semantic action;
- center one on the strongest motion or visual-interest interval;
- center one inside the safest usable span.

Deduplicate variants starting within five output frames. At `1/1`, require the requested duration plus at least `100` milliseconds of source handles. For an explicitly approved speed `num/den`, first budget approximately `output_duration × num/den` of source action, then add handles; never infer speed merely to make a short candidate fill a slot. Keep at most twelve candidates per storyboard slot while preserving at least three distinct scenes or sources when available. These are editorial rules Codex must apply; the storyboard validator does not score or enforce them.

Never time-stretch, freeze, or loop source video in v1. Never cut retained source ambience through detected speech. Retain source ambience only for an explicitly useful story or sync moment; otherwise favor the continuous music bed.

## Select with Codex and validate deterministically

Let Codex choose the complete sequence from the bounded candidate sets. Review the sequence holistically instead of selecting each slot greedily. Rank semantic fit first, then moment completeness and trim safety, narrative linkage, technical quality and crop safety, rhythm and motion fit, transition compatibility, and subject/source diversity.

Avoid a third consecutive clip from the same scene, near-duplicate framing, unexplained motion reversal, and a large adjacent quality mismatch. Treat these as editorial tradeoffs unless the approved brief makes one a hard constraint. Keep at least one plausible alternate for each card and record why it ranked below the selected candidate.

Enforce these hard constraints:

- cover the approved timeline exactly and remain at or below 90 seconds;
- choose one clip for every video slot;
- keep source ranges inside valid decodable spans and prevent overlapping reuse;
- cover every required story tag and mandatory moment exactly once;
- reject known black, frozen, corrupt, or unusable intervals;
- keep ordinary clips between `0.65` and `6` seconds unless the narrative explicitly approves a longer hold;
- satisfy the selected aspect ratio through a safe crop or an approved letterbox policy.

Run the deterministic timeline and coverage validator after Codex selects the sequence. When it rejects a card, substitute a recorded alternate and validate the whole sequence again. If no alternate works, admit secondary candidates, admit bridge candidates at beat edges, inspect the relevant source region more densely, or split a slot at an interior beat while preserving minimum duration. If the sequence still fails, expose the exact empty slot or conflicting requirement. Never duplicate footage or synthesize filler silently.

## Review the storyboard

Show representative frames, source timecodes, planned durations, beat mappings, transition types and durations, crop treatment, and audio intent. Make the semantic reason for every card auditable. Ask for approval of the actual sequence, not merely its visual style.

After preview QC, repair a bad cut by asking Codex to reconsider the affected three-card window with its outer neighbors fixed and using recorded alternates first. Create a new revision when the storyboard was already approved. Preserve the approved narrative unless the finding shows that its structure cannot work.

## Protect supplied voiceover and ambience

Treat voiceover as a fixed supplied track, not as the primary source for automatic story construction. Use an already-local timestamped ASR model only to protect phrase and breath boundaries or to inspect content. Copy its returned project-relative `transcript_path` unchanged onto each relevant timeline clip so QC can resolve it from the project root and test the selected in/out points. Mark speech semantics unverified when ASR is absent or low confidence.

Keep voiceover continuous across visual cuts unless the approved plan requests an edit. The renderer automatically sidechain-ducks music when both music and voiceover tracks exist. Use explicit clip gain/fades for the remaining mix. Fade retained ambience over `50–100` milliseconds—the renderer enforces this range—reject hard speech cuts, and mute ambience instead of compromising the music bed when it cannot be made clean.
