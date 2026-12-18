---
title: Read one call
description: Read a saved call's setup summary, transcript and exchanges from the API, and cut a turn from its recording with FFmpeg.
---

Once a question points at a call, read the call itself: its setup, what the caller and the agent said, and the steps behind each reply. These are the same reads replay uses, as JSON for a script, a notebook or an [assistant](../connect-an-assistant/). The quickest path: read the transcript, find the turn, then cut it from the recording with the line's `ffmpeg_command`.

The summary needs [Numbers only access](../../reference/analysis/#keys). The transcript, exchanges and recording need **Everything**, and each read is audited.

## Check a call's setup

`GET /api/v1/sessions/{id}/summary` shows the call's duration, release, labels, models, turn settings, reply counts, interruptions, dropped drafts and slowest reply, plus whether a recording is available. Dropped drafts count the same way as in the [exchanges](#read-the-evidence-for-an-exchange); without LiveKit agent turns, the counts are `null` with a reason. The slowest reply says whether its time was measured or estimated, with its `trace_url`; the call's `session_url` opens it with your browser sign-in. With Everything access, it also returns a short excerpt of each recorded change to the voice agent's instructions, and the server audits that read. Numbers only access never returns instructions or spoken text.

## Read the transcript and cut a turn from the recording

`GET /api/v1/sessions/{id}/transcript` takes optional `from_seconds` and `to_seconds`. It returns one line per turn: `role`, `content` and `turn_status`, `start_seconds` from the first trace step (`approximate` when it comes from the message time rather than recorded speech), and the line's `span_ids` and `trace_url`. Drafts dropped before they played are left out; read the exchanges for those. Each LiveKit line has `audio_start_seconds` and `audio_end_seconds` from the start of the saved recording. They come from the session report's speech times, or from linked speaking spans for a trace-only line. An unlinked speaking span doesn't give a trace-only line a time. Caller timings can include noise that LiveKit detected as speech. If LiveKit gives several lines the same speech times for one reply, their clips cover the same part of the recording.

For LiveKit's standard stereo Ogg Opus layout, the caller is on channel `0` and the voice agent is on channel `1`. The line gives the speaker's `audio_channel`. If a value is `null`, the line's `missing` object says why. With known offsets and an unknown channel, the command keeps the recording's original channels.

Download the audio from `GET /api/v1/sessions/{id}/audio`, then replace `"<recording>"` in the line's `ffmpeg_command` with the local path quoted for your shell. FFmpeg runs on your machine. For example, an invented agent turn from 2.5 to 3 seconds gets a quarter-second of padding on each side:

```sh
ffmpeg -ss 2.250 -i "call.ogg" -t 1.000 -af "pan=mono|c0=c1" turn.wav
```

## Read the evidence for an exchange

An exchange is one caller turn together with everything the agent did in reply: for example, the caller asks for the opening hours, the model drafts an answer, calls a tool, and the voice speaks the result. For speech before the caller spoke, the exchange starts with the agent's own turn. Its ID is that saved step's ID.

`GET /api/v1/sessions/demo-a/exchanges?exchange_id=a41f` returns one exchange. Use `?from_seconds=10&to_seconds=15` to read exchanges overlapping that part of the trace instead. These bounds, and each exchange's `start_seconds` and `end_seconds`, count from the first trace step; `audio_start_seconds` and `audio_end_seconds` count from the recording's start.

`caller.final_transcripts` is what speech recognition wrote, and `caller.history` is what the session report kept. The reply's `drafts` show model requests and any saved answers; if LiveKit recorded only changes to the request, `base_span_id` identifies the earlier request. `agent_turns[].tts_requests` shows the text sent to the voice. A turn's or draft's `status` uses the same words as the `turns` dataset: `spoken`, `partly_played` (with `played_seconds`) or `abandoned`. It describes audio sent, and can't tell you whether it was pronounced correctly; a turn with model text but no sign of speech, such as a goodbye before a tool ends the call, has `status: null`. A caller-to-reply link is a guess from time. A caller turn where speech recognition wrote nothing, such as noise, keeps its own exchange flagged `no caller transcript`, and the reply stays with the caller's last words. Links within a reply use saved parent steps when available. Tool evidence can appear in two exchanges if it runs into the next turn.

A draft is one model request for the reply. It is dropped when another request replaced it inside the same turn, or when its turn was abandoned before anything played. A request that only called a tool is a draft but not a dropped one, so a normal tool reply shows `2 drafts, 1 played`, and the flag adds `, 1 dropped` only for real drops. `flags` are short sentences for people; each one comes from fields in the same exchange, such as `dropped_drafts`, so a program should read those fields instead.

`timing.total_ms` uses the same measured or estimated time as `/metrics`. When two replies played, as with a short filler before the answer, the timing comes from the one LiveKit timed. The extra end-of-turn wait excludes the transcription delay. The stages can still overlap: if they exceed the total, there is no residual `other_overhead_ms`. See `missing` for the reasons a value is unavailable. Each exchange, turn, draft and tool has a `trace_url` that opens the saved step with your browser sign-in.
