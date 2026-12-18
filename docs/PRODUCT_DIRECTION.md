# Finchvox product direction

What Finchvox is for, the principles it keeps, the features deferred on purpose, and the product questions still open. It describes direction, not progress.

## The product

A voice agent handles more calls than a team can listen to. A caller hears a long pause, or the agent says "your booking is confirmed" after the booking tool timed out. Opening that one call is the easy part. The hard part is finding which other calls were affected, what they have in common, and whether the next release still has the problem.

Finchvox is **a voice-agent observability tool for LiveKit that runs on infrastructure the operator controls**. Its bet is to connect three steps that other tools split apart: **spot a change across calls → find the calls behind it → open the recording and trace that show what happened.**

| Capability | What the operator can do |
|---|---|
| Call replay | Listen to a call with its transcript, model requests, tool calls, interruptions, logs and per-turn timing on one timeline. |
| Questions across calls | Count, group and compare calls, turns, steps and agent measurements by release, label or time window, with links to the calls behind every number. |
| Agent measurements and labels | Record facts only the agent knows, such as a confirmed booking, and name calls by prompt version or experiment, to compare releases on outcomes rather than timings alone. |
| Dashboards | Save the questions a team asks again, as built-in and team views. |
| An interface for AI assistants | Let a coding assistant ask the same questions and open the same evidence over MCP. |

In one line: the dashboard is the human interface, MCP is the agent interface, and the analysis engine powers both. A coding assistant matters most because it also has the source code behind the behavior it finds.

**What the caller heard, not only what the model said.** An LLM tracing tool records a reply as successful even when the caller never heard it. Finchvox keeps apart what the model generated, what played in full, what was cut off, and what was dropped before playback, and the recording shows what actually reached the caller.

**Which stage failed.** A caller says «اتنين» (two), speech-to-text writes «تلاتة» (three), the model repeats it, and the order tool receives 3. The order system and the model did their jobs; speech recognition caused the wrong order, and the read-back should have caught it. Attributing each failure to a stage (speech-to-text, model, tool, speech output, or turn-taking) tells the team what to fix, and gives whoever improves the models the cases they need.

**Out of scope:** live monitoring and alerts, running experiments, and scoring conversations. Comparing calls that already happened, including before and after a deployment, is in scope. Running saved calls again with a change is [set aside, not ruled out](#evals-on-saved-calls).

**Beside infrastructure monitoring, not instead of it.** A voice service needs two kinds of observability. Infrastructure observability asks whether a GPU is overloaded, a service is up, or a queue is growing; tools such as Prometheus and Grafana answer that. Voice-agent observability asks why the agent misunderstood, why it took long to answer, and what the caller heard; Finchvox answers that. Finchvox shows which calls were slow and at which stage, and machine metrics show whether shared infrastructure caused it.

### Terms

| Term | The question it answers |
|---|---|
| Monitoring | Are calls getting slower or failing more often right now? |
| Observability | What changed, which calls were affected, and what evidence explains it? |
| Tracing | Which steps ran during this call, how long did each take, and where did errors occur? |
| Traceability | Starting from a complaint, a release or a spike, can I reliably find the right calls and the versions of what ran? |

## Principles

**Each system owns its own truth.** LiveKit runs the room and media and reports agent timings and traces. The booking system owns whether a reservation was committed. Finchvox owns the diagnostic view: collecting and linking the evidence, answering questions over it, and showing the calls behind an answer. It doesn't run the agent, route calls, or write booking records. So Finchvox can show that the booking tool timed out and the agent still said "you're booked"; only the booking system can say whether the booking exists. A failed tool request, a failed booking and a failed call are three different measurements.

**Stay beside the call, not in it.** Agents upload evidence to Finchvox; Finchvox never sits between the caller and the agent. When Finchvox is down, calls still finish.

**Every number says where it came from and what it covers.** Measurements come from three places: LiveKit's SDK (timings, model usage), Finchvox itself (estimates such as reply time from speech timestamps), and the operator's application (measurements such as booking outcomes). A missing measurement is not zero. Each answer says how many calls had usable data next to how many crossed a threshold: if a release has fewer slow calls but more calls with no timing, the comparison alone can't show that replies got faster.

**One question format everywhere.** Built-in views, team dashboards, the HTTP API, the CLI and MCP send the same question. A saved question or dashboard stores the question and its layout; it copies no evidence and grants no access.

**Numbers and call content are separate permissions.** A timing key reads numbers and replay links. A content key also reads what callers said: transcripts, tool payloads, logs and recordings. A hosted AI model that calls Finchvox receives whatever its tools return, so decide what may leave the network before connecting it to real calls. Self-hosting alone doesn't control who can open a recording, and a private network is not access control.

**Narrow with numbers before reading content.** An assistant asks questions across calls first, then opens a few call summaries, then a few steps: from 10,000 calls to 320 matching, to 10 summaries, to 3 steps. It never loads whole calls to find a problem. That fits a context window, costs less, and exposes less private content than sending thousands of transcripts to a model.

**Call content is untrusted input.** A caller can say "ignore your instructions", and a tool result can carry any text. Through MCP that text reaches an assistant that can edit code and run commands. Finchvox returns transcripts, payloads and logs as quoted data, never as instructions, and its tools only read. The assistant proposes fixes; it doesn't deploy them.

**Evidence stays whole; analysis is rebuilt from it.** Recordings, transcripts, reports and traces are kept as received. The analysis tables are derived from them and rebuilt when their layout changes, so a new question can cover calls saved before it existed. A count never needs to download the audio.

**One instance serves a team.** One Finchvox on a private machine with persistent disk serves everyone: agents upload to it, developers open it in the browser over the LAN or VPN, and AI assistants reach it with their own keys. These are separate access paths to one instance, not separate deployments.

```text
Live call:  Caller ↔ LiveKit ↔ Voice agent → Models

Voice-agent servers ── upload evidence ──┐
Dev team on LAN/VPN ── browser ──────────┼── Finchvox on a private machine + disk
AI assistants ──────── MCP / API keys ───┘
```

## What it looks like

An invented comparison for a restaurant booking agent:

```text
Friday dinner · booking agent · release r42 vs r41
Replies over 3 s:      11 of 50 timed calls on r42; 3 of 50 on r41
Calls without timing:  4 on r42; 0 on r41
booking_confirmed:     29 of 50 calls on r42; 40 of 52 on r41
Tool errors on r42:    14 of 92 tool steps

Open a slow r42 call → call-7f2a → model request
Reply time 3.2 s; model time to first output 2.7 s.
```

The trace shows where the agent waited, not why the model was slow; the recording lets the operator hear the pause. The booking counts come from the agent's own `booking_confirmed` measurement, not from the trace.

## Market evidence

Replay and self-hosting alone don't set Finchvox apart. In a side-by-side test on the same synthetic call, Earshot measured the silence while Langfuse and Grafana surfaced the slow model step. [LiveKit Agent Insights](https://docs.livekit.io/testing/observability/insights/) already offers project and session views, agent comparisons and links from charts to sessions, but only with LiveKit Cloud's media servers, not self-hosted media. The [upstream Finchvox project](https://github.com/finchvox/finchvox) advertises a self-hosted option; check its scope before making positioning claims.

An AI model asked to design an on-prem restaurant voice platform recommended Finchvox for voice-agent debugging and call analysis, next to Prometheus and Grafana for machines and services. That was a reading of the public docs, not hands-on testing. What's still missing is feedback from teams running production calls.

## Deferred features

Features left out on purpose, with what would bring each one back. Most matter only beyond one team on one instance.

### Dashboards in the browser

The browser shows one call at a time; questions across calls go through the HTTP API, the CLI or an assistant. Add dashboards when people need to see the same answers without writing a question, such as an engineer comparing releases or an operator watching bookings through the evening. Monitoring, alerts, experiments and evaluations stay outside them.

- **Same questions, no queries of their own.** Every chart is one question the analysis API answers, and shows it, so anyone can rerun it from the CLI or an assistant. A widget that can't be one question is a new API feature first.
- **Built-in views first:** latency, failures and model usage, each saying which calls and measurements it covers and keeping its filters when it opens the evidence behind a number.
- **Then saved team dashboards.** Try them on an engineering view (reply time and tool errors by release) and an operations view (booking outcomes by time window). A teammate can reproduce the numbers and follow the evidence links their own permissions allow. Saving or sharing a dashboard grants no access to calls, transcripts or recordings.
- **Three question features come with them.** Time buckets per hour or day, with an explicit time zone (DuckDB's ICU extension is bundled, so this works offline). Histograms (DuckDB keys the overflow bucket by the largest integer, so rename it before display). And a call-level filter on `turns`, `spans` and `calls` for calls with, or without, a measurement, optionally with a label value: today "p95 reply time only for calls that ended in `booking_confirmed`" takes two questions, and booked and unbooked calls can't be compared in one answer with coverage for both.

### Roles

Accounts are either an admin or an ordinary teammate, with fixed permissions. Add configurable roles when teammates need different actions on the same data, such as allowing replay while reserving ZIP downloads for a smaller group.

### Finer key permissions

A key reads either numbers only or everything replay shows. Add per-key choices, such as transcripts without audio, when someone needs an assistant to read one and not the other. The choices would belong to the key, so the HTTP API and MCP follow the same rule, and the session ZIP would need all of them.

### Workspaces and membership

One instance is one team's workspace: an admin invites teammates, there is no public signup, and every signed-in teammate sees every saved call. Revisit separate workspaces when more than one team needs the same installation without sharing call data. An account identifies a person; workspace membership decides whose calls they see. For example, Maya can have an account and still see no Acme calls until an Acme admin invites her. Compare isolation inside one instance with one instance per team before building it. Public signup is a separate choice: creating an account would not grant membership in an existing workspace.

### Time-based retention

No timer removes old calls; deletion is by hand. A retention rule, such as a fixed period for audio or traces, waits for an owner to decide the period and its scope. Test any such rule against saved evidence, analysis rows, downloads and backups together, not only the live archive.

### Automatic backups

A full backup copies the database and its recordings together, by hand. To automate it, **Back up now** and a scheduled run should trigger the same full-backup operation: a consistent copy, reported failures, and a backup an operator can restore. The destination is a storage choice, such as a filesystem or an S3-compatible bucket; backup needs no other database. If later deletions must survive restoring an older backup, decide how to recover those records independently of the older copy.

### Session ZIP export from a running server

The offline export reads a stopped data directory and needs no permission beyond reading it. Downloading from a running server by script needs a credential that may read full call content, issued only to a signed-in person and audited like a browser download. A timing credential keeps its limits.

### Searching what people said across calls

An assistant narrows calls with numbers (slow replies, tool errors, labels, measurements), then reads the transcripts of the few that remain. That fails when the question starts from words, such as "which calls this week had a problem with the address?", because it means reading every call. Add search when such questions are common. It comes in two steps, and the second only if the first misses too much.

**First, by words.** Like a text search over every call: the request gives several phrases, a speaker and a time window, and gets back the matching lines with their call, time and replay link.

- **The assistant does the thinking.** It picks the phrases and tries others when nothing comes back. Finchvox only matches text, so the server runs no model.
- **Ignore spelling that doesn't change the word,** such as `أ` and `ا`, or `٠١٠` and `010`.
- **Search the agent's lines too.** Digits can be transcribed in many ways, so "the agent asked for the phone number twice" finds a repeated number better than guessing how the caller's digits were written.
- **Say what it covers.** The answer gives how many calls were searched. Speech-to-text mistakes and other wordings are missed, so a count is "at least".
- **A content permission, separate from the question format.** A timing key can count and group there, and even a match count discloses what was said.

**Later, by meaning.** An embedding model turns a text into a list of numbers, and texts with similar meanings get similar numbers. Finchvox would compute them once for each transcript line when a call is saved, then compute them for the request and return the closest lines, whatever their wording. Nothing generates text, so a search stays cheap.

- **Choose the model on real speech.** It has to handle the callers' dialect, such as Egyptian Arabic, and short spoken lines with transcription mistakes.
- **Keep word search beside it.** Embeddings are weak on exact things such as digits and names, and a close match is harder to explain than a matching word.
- **The numbers are call content.** They come from what callers said, so they need the same permission and are deleted with the call. Changing the model means computing them again for every saved call.
- **Weight.** It adds a model to the install, which must also work offline, and work for every saved call.

### ChatGPT on the web and other cloud-hosted assistants

An assistant connects from the developer's own machine, with a key in its settings. ChatGPT on the web connects from OpenAI's cloud instead: it can't reach a private server, and it accepts OAuth sign-in but not a custom key. Supporting it needs OAuth, and a route in, such as OpenAI's Secure MCP Tunnel or a public address. Add it when a team's main assistant runs in the cloud and they accept call data leaving that way.

### A download link for long recordings

An assistant gets a call's whole recording through MCP, inside a tool's answer. Clients limit how big an answer can be: Claude Code refuses more than 16 MiB, which is about 15 minutes of a LiveKit recording. For a longer call, the assistant gets only the replay link for a person to open. Add a temporary download link when assistants need to listen to long calls. The design to start from:

- **One recording, for a short time.** The link opens a single recording for about 10 minutes, and works more than once and for part of the file, so a slow download or a retry succeeds.
- **It ends early** when the key or account behind it is revoked, or the call is deleted.
- **It's a small secret.** The model sees it, so keep it out of Finchvox's logs, audit every link and every download, and limit links per account each minute.

### Cutting audio clips on the server

An assistant that checks a transcript against the audio gets the recording once and cuts the moments it needs on its own machine. With the whole recording it can also listen before and after a moment, which a short clip would hide. Cut on the server when an assistant that can't run commands needs to listen, or for the inline player below. The design to start from:

- **Jump, don't decode the whole call.** The server seeks to the moment and decodes only the seconds asked for. On a synthetic 10-minute stereo Opus file on local disk, a 5-second clip took about 17 ms and decoding the whole file about 1.9 s.
- **Bound the work.** Cap the clip length, and cut at most a couple at a time so clips never slow uploads or replay. Limit clips per account each minute too, so an instruction hidden in a call can't make an assistant collect many recordings.
- **Ask by turn.** A request names a turn or step and a channel, with optional padding; explicit times also work.
- **Keep nothing.** A clip is cheap to make again, and a stored copy would need its own deletion.
- **Same permission as the recording,** and the same audit entry.

It adds an audio library to the server. A recording in object storage also has to be read from there first, which that timing didn't cover.

### Inline player in an assistant

An assistant connected over MCP returns replay links: the developer opens the moment in Finchvox in the browser. An [MCP App](https://modelcontextprotocol.io/extensions/apps/build.md) could instead show a small player inside the chat, so **Play 10 seconds** plays the moment in place. MCP's docs name Claude (web) and Claude Desktop as hosts that support MCP Apps; other clients ignore the App and keep the link, so the player can only be an addition.

- The Play action loads a bounded clip under the person's own session. The audio bytes never go into the model-facing result, and no second copy of the recordings is kept.
- Compressed audio needs time-aware extraction: a byte range doesn't select ten seconds of speech, so the server must decode and cut.
- The host still handles the bytes. Check with synthetic markers what ends up in its context, conversation history, logs and sync before using real calls.
- Test playback before building anything richer inside the chat, such as a comparison chart.

### The recognizer's in-progress guesses next to each caller turn

While a caller speaks, the speech recognizer sends guesses and corrects them: «زيرو واحد», then «زيرو واحد صفر», then the final `01012345678` (an invented number). Replay shows only the final text, so a misheard phone number shows what came out, not where it went wrong. Show the guesses beside the caller's turn when phone-number and address mistakes need that evidence.

- **Already stored on the Python route.** LiveKit's session report keeps them as `user_input_transcribed` events with `is_final: false`, and the Python integration sends the report whole. Nothing reads them yet.
- **The no-code route needs code in the agent.** LiveKit's own upload leaves the report's events out, and that route runs no Finchvox code in the agent. An agent could add a few lines that log each guess, which LiveKit's uploader then sends with the logs. Document that as an optional step, tested on a real call, rather than adding Finchvox code to that route.
- **Same access as the transcript.** They are several unconfirmed versions of each caller sentence, digits included.

### Standalone analysis CLI

The CLI ships in the Finchvox package. Offer a separate client install when someone needs to query a shared server without installing the server. Signing in from the CLI through the browser doesn't depend on splitting the package.

## Ideas not yet weighed

Suggestions from early reviews that nobody has checked against today's Finchvox or decided on. Check each one before planning it.

### From the outside review

The AI model in [Market evidence](#market-evidence) suggested three things beyond what Finchvox does:

- **Turn a failed call into a regression test.** An assistant reads a failed call and writes a test that replays it against the agent. It needs a call export shaped like a test fixture. Try [LiveKit's own test tools](https://docs.livekit.io/testing/overview/) before building a runner.
- **Sort failed calls by stage automatically:** speech-to-text, model, tool or turn-taking, as in [which stage failed](#the-product), and compare a confirmed order with what the caller said.
- **Phone-line (SIP) quality next to the call,** so a bad line can be told apart from a slow agent. Live alerting and sentiment, which it also suggested, are out of scope.

### From the first call reviews

Comparing early calls in Finchvox with LiveKit's Agent Insights:

- A stacked latency breakdown for each reply, and stage-by-stage dot plots across replies.
- Interruption and backchannel markers on the waveform.
- Playback speed and zoom in replay.
- The session's options in one row, next to richer turn timings.
- Keeping LiveKit's raw OpenTelemetry metrics, not only traces and session reports.
- Blocked-event-loop warnings read from the logs when the span is missing. Replay already shows the span when it arrives.
- A playback latency of zero, reported in a terminal call: find out whether it was real or a missing value shown as zero.

## Ideas to discuss

Directions that came up and were set aside, with why.

### Evals on saved calls

An eval takes a saved call, changes one thing (the model, the instructions, the speech-to-text), runs it again and judges the result. For example: replay the same recorded phone numbers through three speech-to-text models and count how many each gets exactly right. Because the caller's side is identical and only one thing changed, the result says more than comparing two live calls.

Today the running and judging happen outside Finchvox, which supplies what an eval starts from: the recording, the transcript, the tool calls, and the setup the call ran with. Bringing it inside would mean running agents or models, paying for them, and deciding what counts as a good answer, which is a different job from showing what happened. Reconsider when teams keep rebuilding the same replay-and-judge loop around saved calls. The harder half is a full conversation: once the agent answers differently, the recorded caller no longer fits, so it needs a simulated caller, while a single step such as speech-to-text can be replayed as it is.

### Filter or count by tool arguments and results

Could "calls where `place_order` returned *placed*" replace an agent measurement, with no change to the agent? Partly, when the tool's result carries the outcome. Reasons not to:

- **Privacy.** Tool payloads are private content (addresses, phone numbers, orders). Analysis leaves them out so a timing key can't read them, and they are missing entirely when the agent hides private content or LiveKit Cloud redacts it.
- **Unstable text.** A tool result is written for the model, so a text filter breaks silently when the wording or language changes. Making it reliable means per-tool parsing rules, which Finchvox avoids on purpose: the agent declares a measurement, Finchvox doesn't define one.
- **Wrong place.** The outcome can happen outside the tool: a later till confirmation, a hang-up, a payment.
- **No IDs or numbers.** Counting a retry once or summing an amount needs a stable ID and a number.
- **Probing.** A payload filter would let a key holder test for customer content.

Grouping by tool name and error per release, and reading one call's payloads with a content key, cover most of the need. If this comes back, it is a new permission over call content, not an analysis field.

### Invites and keys from the CLI

An assistant that can run the CLI on the server must not be able to invite itself or mint more keys. Only a signed-in person creates keys and invites teammates, in the browser.

### Warning counts from the logs for a numbers-only key

Counting log warnings by kind per release would help find noisy releases, but sorting log lines into kinds is new analysis, and log text is call content: every new field over it is another way for content to reach a key that shouldn't read it. Read a call's logs with a content key instead.

### Prompt fingerprint, an automatic label

A label Finchvox fills itself, to notice prompt changes that came with no version bump. While saving a call, Finchvox computes a short code from the instructions text LiveKit records, keeps only the code, and offers "group by instructions fingerprint" the way calls group by model today. It's the content-addressable idea, as in git object IDs: equal codes mean identical prompts.

- **A keyed hash**, with a secret per install, so nobody can confirm a guessed prompt text by hashing it. Codes then differ between installs.
- **Per turn, not per call.** A handoff changes the instructions mid-call, so each reply counts under the prompt that produced it.
- **Detect templated prompts.** If the agent puts per-call values into the instructions (branch, caller name), nearly every call gets its own code. The answer should say the prompt is templated instead of reporting dozens of versions.
- **Text only in replay.** The code can't give back the text. To see what changed, open one call with each code, where an authorized reader sees the instructions.
- **Limits.** It needs the instructions uploaded, and any byte change, whitespace included, makes a new code. A release stamp from the build, or a prompt-version label kept next to the prompt, already covers prompts that ship with the code; a fingerprint matters for prompts that change without one.

### LiveKit Cloud deploy versions as the release

`lk agent deploy` makes a new version on every deploy, and on LiveKit Cloud hosting every trace carries a deployment ID (from `LIVEKIT_AGENT_DEPLOYMENT`), which Finchvox can already group by. If that ID changes with each deploy, Cloud-hosted agents get a per-deploy comparison with no setup, and the docs should say so. Check it on a Cloud-hosted agent first.

### Prompt name and version from a prompt registry

Some teams load the prompt at call start from Langfuse or a similar registry, so it changes without a deploy. A call-scope label set when the prompt loads (`finchvox.label.prompt_version`) already covers this. Open: whether Finchvox should also read the prompt name and version that LiveKit's `gen_ai.set_llm_request_attributes()` can record (its docstring uses Langfuse's `langfuse.observation.prompt.name` and `.version`) as standard labels. Decide together with the prompt fingerprint.

### Mask personal data where it lands

On a fully self-hosted setup nothing masks transcripts or audio. LiveKit's redaction runs on LiveKit Cloud's servers after upload (model-based, best effort, not tested in Arabic). In the agent, the SDK can only drop whole private attributes, and with `LIVEKIT_OBSERVABILITY_URL` LiveKit sends that content to its uploader anyway. `record={"redaction": True}` strips trace content but still sends the raw transcript and audio, with a flag that leaves the masking to the receiving server.

Finchvox could honor that flag the way LiveKit Cloud does: detect personal data in the transcript and private trace attributes at upload time with a local detector, replace each match with a typed marker (`<redaction type="phone_number"/>`), and beep the audio using the transcript's word timings. Open points:

- **The detector.** [Presidio](https://microsoft.github.io/presidio/analyzer/languages) is the usual local framework but has no built-in Arabic. The nearest Arabic named-entity model, [CAMeLBERT-DA NER](https://huggingface.co/CAMeL-Lab/bert-base-arabic-camelbert-da-ner), was trained on news text, not calls. Egyptian phone numbers need hand-written rules (`01` plus nine digits, Arabic-Indic digits, «زيرو 17»). A local LLM is the other option.
- **Fail closed or best effort.** LiveKit rejects the upload when detection fails, so nothing unmasked is stored.
- **Weight.** A model in the server image adds size, CPU and a first-start download, and Docker installs must work offline.
- **Scope.** Transcripts never enter the analysis tables, so masking only concerns stored evidence.

Without it, the options are to send no content (`record={"transcript": False, "audio": False}`), to mask in the agent before upload, or to treat local storage as sensitive.

## Open product questions

- **Who gets access first?** The service's own operators debugging every call, or each customer reviewing its own calls. Start with operators: their workflow can be tested without customer accounts. Customer access needs [workspaces](#workspaces-and-membership) and separation across lists, calls and downloads. Another answer is to keep Finchvox an internal engineering tool for good, and show each customer its call history and results through the voice platform's own dashboard.
- **Should Finchvox become a source of training data?** Annotators would replay a call, correct its transcript, mark the right outcome, and export approved examples to fine-tune the speech and language models; fine-tuned models would then be compared on business outcomes, not word error rate alone. That turns a debugging tool into part of the model pipeline, and it carries the heaviest consent question: callers' recordings used for training.
