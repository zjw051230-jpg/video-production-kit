# Voice handoff v1

`voice-handoff.v1.schema.json` defines the portable `media-production-voice-handoff.v1` contract. `voice-handoff.v1.example.json` is a synthetic example that follows the schema.

An exported bundle contains a `voice-handoff.v1.json` manifest and an `audio/` directory. Each track's `audio_relpath` is a POSIX path relative to the bundle root. Consumers should verify each file against its SHA-256 digest and should reject incomplete required coverage unless the corresponding line has an explicit reviewer waiver.

The exporter includes only existing MP3 files that are approved and have a `pass` or `warn` QC verdict. It records missing required lines in `missing_line_ids`; waived lines appear in `waived_line_ids`. Caption text is omitted by default. Pass `--include-captions` to include it in each exported track.
