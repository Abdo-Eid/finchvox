function sessionDetailApp() {
    return {
        sessionId: null,
        serviceName: null,      // Session service selected by the server
        platform: null,         // Platform type: 'pipecat' or 'livekit'
        spans: [],              // Original spans from API
        // Display preferences from Settings, kept current by applyPreferences().
        preferences: window.FinchvoxPreferences.load(),
        inspectorWidth: window.FinchvoxPreferences.load().inspectorWidth, // px, both inspectors
        inspectorResizing: false, // True while the inspector edge is being dragged

        deletingSession: false,
        access: { operator: false },
        deleteError: '',

        // Audio player mixin (state and methods from audio_player.js)
        ...audioPlayerMixin(),

        // Trace view mixin (state and methods from trace_view.js)
        ...traceViewMixin(),

        // Logs view mixin (state and methods from logs_view.js)
        ...logsViewMixin(),

        // Conversation view mixin (state and methods from conversation.js)
        ...conversationViewMixin(),

        // Metrics view mixin (state and methods from metrics_view.js)
        ...metricsViewMixin(),

        // Environment view mixin (state and methods from environment_view.js)
        ...environmentViewMixin(),

        // Timeline state
        minTime: 0,
        maxTime: 0,

        // Real-time polling state
        isPolling: false,
        pollInterval: null,
        fetchingTrace: false,
        consecutiveErrors: 0,

        async init() {
            const pathParts = window.location.pathname.split('/');
            this.sessionId = pathParts[pathParts.length - 1];

            if (!this.sessionId) {
                console.error('No session ID in URL');
                return;
            }

            this.initLogsView();
            if (typeof loadFinchvoxAccess === 'function') {
                loadFinchvoxAccess().then(access => { this.access = access; });
            }
            await this.loadTraceData();
            this.loadLogsIfNeeded();
            this.loadConversationIfNeeded();
            this.loadMetricsIfNeeded();

            // Disabled: Real-time polling not currently supported for logs
            // const conversationSpan = this.spans.find(s => s.name === 'conversation');
            // const shouldPoll = !conversationSpan || // No conversation span yet - might be created later
            //                    (conversationSpan && !conversationSpan.end_time_unix_nano); // Conversation exists but not ended
            //
            // if (shouldPoll) {
            //     this.startPolling();
            // }

            this.initAudioPlayer();
            this.initKeyboardShortcuts();
            this.initTimelineResize();
            this.initPreferenceUpdates();
            this.initCleanup();

            this.openCitedSpan();
        },

        isAgentInsightsView() {
            return ['conversation', 'trace', 'logs'].includes(this.selectedView);
        },

        openDeleteDialog() {
            if (!this.sessionId || this.deletingSession || this.$refs.deleteDialog.open) return;
            this.deleteError = '';
            this.$refs.deleteDialog.showModal();
        },

        async deleteSession() {
            if (!this.sessionId || this.deletingSession || !this.$refs.deleteDialog.open) return;
            this.deletingSession = true;
            this.deleteError = '';
            try {
                // Stop local playback before asking the server to remove the audio.
                this.getAudioPlayer()?.pause();
                const response = await fetch(`/api/sessions/${encodeURIComponent(this.sessionId)}`, {
                    method: 'DELETE',
                });
                if (!response.ok) {
                    const { detail } = await response.json().catch(() => ({}));
                    throw new Error(detail || `Could not delete this session (HTTP ${response.status}).`);
                }
                window.location.replace(response.status === 202 ? '/?recording-cleanup=pending' : '/');
            } catch (error) {
                this.deleteError = error.message || 'Could not delete this session.';
            } finally {
                this.deletingSession = false;
            }
        },

        enrichSpan(span) {
            // Report-only events have their own display timestamp and no saved span timing.
            const timing = span.timing;
            return {
                ...span,
                startMs: Number((timing ? timing.start_time_unix_nano : span.start_time_unix_nano) ?? NaN) / 1_000_000,
                endMs: Number((timing ? timing.end_time_unix_nano : span.end_time_unix_nano) ?? NaN) / 1_000_000,
                durationMs: timing ? timing.duration_ms
                    : (Number(span.end_time_unix_nano) - Number(span.start_time_unix_nano)) / 1_000_000,
            };
        },

        updateTimelineBounds() {
            let start = Infinity;
            let end = -Infinity;
            for (const span of this.spans) {
                if (Number.isFinite(span.startMs)) start = Math.min(start, span.startMs);
                if (Number.isFinite(span.endMs)) end = Math.max(end, span.endMs);
            }
            this.minTime = start === Infinity ? 0 : start;
            this.maxTime = end === -Infinity ? this.minTime : end;
        },

        async loadTraceData() {
            try {
                const response = await fetch(`/api/sessions/${this.sessionId}/trace`);
                if (response.status === 401) window.location.reload();
                if (!response.ok) throw new Error(`HTTP ${response.status}`);
                this.applyTraceSnapshot(await response.json());
            } catch (error) {
                console.error('Failed to load trace:', error);
            }
        },

        applyTraceSnapshot(data) {
            const oldSpans = this.spans;
            this.spans = data.spans.map(span => this.enrichSpan(span));
            for (const key of ['selectedSpan', 'highlightedSpan', 'hoveredSpan', 'chunkHoveredSpan']) {
                const id = this[key]?.span_id_hex;
                if (id && oldSpans.some(span => span.span_id_hex === id)) {
                    this[key] = this.spans.find(span => span.span_id_hex === id) ?? null;
                }
            }
            if (!this.selectedSpan && this.isPanelOpen) this.closePanel();

            const previousAudioStart = this.audioStartMs;
            this.platform = data.platform || 'pipecat';
            this.audioStartMs = data.audio_start_time_unix_nano
                ? Number(data.audio_start_time_unix_nano) / 1_000_000
                : null;
            this.serviceName = data.service_name;
            this.updateTimelineBounds();
            this.buildWaterfallTree();
            return oldSpans.length !== this.spans.length || previousAudioStart !== this.audioStartMs;
        },

        isUserTyping() {
            const activeElement = document.activeElement;
            return activeElement && (
                activeElement.tagName === 'INPUT' ||
                activeElement.tagName === 'TEXTAREA' ||
                activeElement.contentEditable === 'true'
            );
        },

        handleKeydown(event) {
            if (this.$refs.deleteDialog?.open || this.isUserTyping()) return;
            if (event.defaultPrevented || event.target?.closest?.(
                'button, a[href], select, summary, [role="button"], [role="separator"], [contenteditable]'
            )) return;

            if (this.selectedView === 'logs') {
                if (this.handleLogsKeydown(event)) return;
            }

            const handlers = {
                ' ': () => this.togglePlay(),
                'ArrowLeft': () => this.skipBackward(5),
                'ArrowRight': () => this.skipForward(5),
                'ArrowUp': () => this.navigateToPreviousSpan(),
                'ArrowDown': () => this.navigateToNextSpan(),
                'Escape': () => this.selectedSpan && this.closePanel(),
                'Enter': () => this.highlightedSpan && this.selectSpan(this.highlightedSpan, true)
            };

            const handler = handlers[event.key];
            if (handler) {
                event.preventDefault();
                handler();
            }
        },

        initKeyboardShortcuts() {
            if (this.keyboardHandler) return;

            this.keyboardHandler = (event) => this.handleKeydown(event);
            document.addEventListener('keydown', this.keyboardHandler);
        },

        // Follow Settings changes made here or in another tab.
        initPreferenceUpdates() {
            if (this.preferencesHandler) return;
            this.preferencesHandler = (event) => this.applyPreferences(event.detail);
            window.addEventListener(window.FinchvoxPreferences.CHANGE_EVENT, this.preferencesHandler);
        },

        // CSS follows the theme and text size by itself; the waveform and charts
        // are drawn on canvases, so they are redrawn with the new colours.
        applyPreferences(next) {
            const previous = this.preferences;
            this.preferences = next;
            if (!this.inspectorResizing) this.inspectorWidth = next.inspectorWidth;
            if (previous.theme === next.theme && previous.textSize === next.textSize) return;

            const colors = this.getWaveColors();
            this.getAudioPlayer()?.setOptions({
                waveColor: colors.agent.waveColor,
                progressColor: colors.agent.progressColor,
                splitChannels: [colors.user, colors.agent],
            });
            if (Object.keys(this.metricsCharts || {}).length) this.initMetricsCharts();
        },

        // Inspector width: drag its left edge, or use the arrow keys on it. It is
        // kept between 320 and 900 px and leaves at least 240 px of the page,
        // and saved with the display preferences when the drag ends.
        clampInspectorWidth(width) {
            const range = window.FinchvoxPreferences.INSPECTOR_WIDTH_RANGE;
            const viewport = document.documentElement?.clientWidth || window.innerWidth || 0;
            const max = viewport ? Math.max(range.min, Math.min(range.max, viewport - 240)) : range.max;
            return Math.round(Math.min(max, Math.max(range.min, width)));
        },

        startInspectorResize(event) {
            if ((event.button !== undefined && event.button !== 0) || this.inspectorResizing) return;
            this.inspectorResizing = true;
            const viewport = () => document.documentElement?.clientWidth || window.innerWidth || 0;
            const onMove = (move) => {
                this.inspectorWidth = this.clampInspectorWidth(viewport() - move.clientX);
            };
            const finish = () => {
                document.removeEventListener('pointermove', onMove);
                document.removeEventListener('pointerup', finish);
                document.removeEventListener('pointercancel', finish);
                this.inspectorResizing = false;
                this.saveInspectorWidth();
            };
            document.addEventListener('pointermove', onMove);
            document.addEventListener('pointerup', finish);
            document.addEventListener('pointercancel', finish);
            // Keeps the drag ending cleanly when the button is released outside the window.
            try {
                event.target?.setPointerCapture?.(event.pointerId);
            } catch {
                // Pointer capture is optional.
            }
        },

        nudgeInspector(direction) {
            this.inspectorWidth = this.clampInspectorWidth(this.inspectorWidth + direction * 20);
            this.saveInspectorWidth();
        },

        saveInspectorWidth() {
            window.FinchvoxPreferences.save({ inspectorWidth: this.inspectorWidth });
        },

        initCleanup() {
            if (this.pageHideHandler) return;
            this.pageHideHandler = (event) => {
                if (event.persisted) {
                    this.stopPolling();
                    this.getAudioPlayer()?.pause();
                } else {
                    this.destroy();
                }
            };
            window.addEventListener('pagehide', this.pageHideHandler);
        },

        destroy() {
            this.stopPolling();
            document.removeEventListener('keydown', this.keyboardHandler);
            window.removeEventListener('pagehide', this.pageHideHandler);
            this.keyboardHandler = null;
            this.pageHideHandler = null;
            this.waveformHoverEvents?.abort();
            this.waveformHoverEvents = null;
            this.timelineResizeObserver?.disconnect();
            this.timelineResizeObserver = null;
            if (this.preferencesHandler) {
                window.removeEventListener(window.FinchvoxPreferences.CHANGE_EVENT, this.preferencesHandler);
                this.preferencesHandler = null;
            }
            const player = this.getAudioPlayer();
            this.audioPlayer = null;
            player?.destroy();
            this.destroyMetricsCharts();
            this.playing = false;
            this.currentTime = 0;
            this.duration = 0;
        },

        isDataReady() {
            return this.spans?.length > 0 && this.duration;
        },

        getChildSpansByName(parentSpan, name) {
            return this.spans.filter(s => s.parent_span_id_hex === parentSpan.span_id_hex && s.name === name);
        },

        collectTextFromSpans(spans, textGetter) {
            return spans.map(s => textGetter(s)).filter(Boolean).join(' ');
        },

        getChildSpansByCategory(parentSpan, category) {
            return this.spans.filter(s =>
                s.parent_span_id_hex === parentSpan.span_id_hex &&
                s._normalized?.category === category
            );
        },

        buildTurnChunk(turn, style) {
            const sttChildren = this.getChildSpansByCategory(turn, 'stt');
            const llmChildren = this.getChildSpansByCategory(turn, 'llm');

            return {
                span_id_hex: turn.span_id_hex,
                span: turn,
                humanText: this.collectTextFromSpans(sttChildren, s => this.getTranscriptText(s)),
                botText: this.collectTextFromSpans(llmChildren, s => this.getOutputText(s)),
                style,
                wasInterrupted: this.wasInterrupted(turn)
            };
        },

        getTurnChunks() {
            if (!this.isDataReady()) return [];

            if (this.platform === 'livekit' && this.conversationMessages?.length) {
                return this.conversationMessages.map((message, index) => {
                    // A dropped draft never played, so it has no place on the audio lanes.
                    if (message.turn_status === 'abandoned') return null;
                    const span = this.getMessageSpan(message);
                    if (!span) return null;
                    const startMs = Number(this.getMessageTimestamp(message)) / 1_000_000;
                    const style = this.getWaveformSpanStyle({
                        startMs, endMs: startMs + span.durationMs,
                    });
                    if (!style) return null;
                    return {
                        span_id_hex: `${span.span_id_hex}-${message.role}-${index}`,
                        span,
                        message,
                        humanText: message.role === 'user' ? message.content : '',
                        botText: message.role === 'assistant' ? message.content : '',
                        style,
                        wasInterrupted: Boolean(message.was_interrupted),
                    };
                }).filter(Boolean);
            }

            return this.spans
                .filter(s => s._normalized?.category === 'turn')
                .flatMap(turn => {
                    const style = this.getWaveformSpanStyle(turn);
                    return style ? [this.buildTurnChunk(turn, style)] : [];
                });
        },

        getInsightEvents() {
            const traceEvents = this.spans
                .filter(span => ['tool', 'handoff'].includes(span._normalized?.event_kind) || this.hasException(span))
                .map(span => ({
                    span,
                    kind: this.hasException(span) ? 'error' : span._normalized?.event_kind,
                    timestamp: span.start_time_unix_nano,
                    title: this.hasException(span)
                        ? (span._normalized?.error_message || `${this.getSpanDisplayName(span)} error`)
                        : this.getSpanDisplayName(span),
                    subtitle: this.getSpanSubtitle(span),
                    source: 'opentelemetry',
                }));

            const reportEvents = (this.conversationEvents || []).map(event => ({
                ...event,
                span: this.enrichSpan(event.span),
                source: event.source || 'livekit_session_report',
            }));

            // SessionReport is richer for tool/handoff rows; keep trace errors and
            // suppress obvious duplicate tool/handoff records when both streams exist.
            const reportKeys = new Set(reportEvents.map(event => this.getInsightEventKey(event)));
            const merged = [
                ...reportEvents,
                ...traceEvents.filter(event => event.kind === 'error' || !reportKeys.has(this.getInsightEventKey(event))),
            ];
            return merged.sort((a, b) => Number(a.timestamp) - Number(b.timestamp));
        },

        getInsightEventKey(event) {
            const span = event?.span;
            const callId = span?._normalized?.tool_call_id || this.getAttribute(span, 'gen_ai.tool.call.id');
            if (callId) return `tool:${callId}`;
            if (event?.kind === 'handoff') {
                return `handoff:${event.subtitle || ''}`;
            }
            return `${event?.kind || 'event'}:${event?.title || ''}`;
        },

        getTranscriptFeedItems() {
            const messages = (this.conversationMessages || []).map(message => ({
                type: 'message',
                timestamp: this.getMessageTimestamp(message),
                message
            }));
            const events = this.getInsightEvents().map(event => ({
                type: 'event',
                timestamp: event.timestamp,
                event
            }));
            return [...messages, ...events].sort((a, b) => Number(a.timestamp || 0) - Number(b.timestamp || 0));
        },

        getMessageSpan(message) {
            if (!message?.span_ids?.length) return null;
            for (const id of message.span_ids) {
                const span = this.spans.find(s => s.span_id_hex === id);
                if (span) return span;
            }
            return null;
        },

        selectConversationMessage(message) {
            this.seekToMessage(message);
            const span = this.getMessageSpan(message);
            if (span) this.selectSpan(span, false);
        },

        selectInsightEvent(event) {
            if (!event?.span) return;
            this.selectSpan(event.span, true);
        },

        getMessageMetrics(message) {
            const metrics = message?.metrics || {};
            const definitions = [
                ['e2e_latency', 'E2E'],
                ['llm_node_ttft', 'LLM TTFT'],
                ['tts_node_ttfb', 'TTS TTFB'],
                ['transcription_delay', 'STT'],
                ['end_of_turn_delay', 'EOU (incl. STT)'],
                ['playback_latency', 'Playback'],
            ];
            return definitions.flatMap(([key, label]) => {
                const raw = metrics[key];
                const seconds = Number(raw);
                if (raw === null || raw === undefined || !Number.isFinite(seconds)) return [];
                return [{ key, label, value: this.formatStageMs(key, seconds * 1000) }];
            });
        },

        // LiveKit reports max(final transcript - caller stop, 0): an exact 0 means the
        // final transcript was ready before the caller was judged to have stopped.
        formatStageMs(key, ms) {
            const early = ['transcription_delay', 'transcription'].includes(key) && ms === 0;
            return early ? '0 ms (ready before stop)' : `${Math.round(ms)} ms`;
        },

        // LiveKit agent turns, and caller turns missing from the history, carry turn_status;
        // other messages only know they were interrupted.
        messageStatusLabel(message) {
            if (message?.turn_status === 'abandoned') return 'draft, not played';
            if (message?.turn_status === 'partly_played') return 'cut off';
            if (message?.turn_status === 'not_in_history') return 'not in chat history';
            return message?.was_interrupted ? 'interrupted' : '';
        },

        messageStatusTitle(message) {
            if (message?.turn_status === 'abandoned') {
                return 'The agent dropped this draft before any of it played, usually because the caller kept talking. It is not in LiveKit\'s chat history.';
            }
            if (message?.turn_status === 'partly_played') {
                return 'This reply started playing and was interrupted, so the caller heard only its start. It is not in LiveKit\'s chat history.';
            }
            if (message?.turn_status === 'not_in_history') {
                return 'LiveKit transcribed this caller turn but left it out of its chat history, so the agent\'s model did not receive these words. The text comes from the trace.';
            }
            return '';
        },

        formatTranscriptConfidence(message) {
            const raw = message?.transcript_confidence;
            const confidence = Number(raw);
            if (raw === null || raw === undefined || !Number.isFinite(confidence)) return '';
            // Some speech providers report 1.0 for every transcript; a constant 100% says nothing.
            if (confidence >= 1) return '';
            return `${(confidence * 100).toFixed(confidence >= 0.995 ? 0 : 1)}%`;
        },

        getSessionAgentLabel() {
            for (const span of this.spans) {
                const value = span._normalized?.agent_label || this.getAttribute(span, 'lk.agent_label') || this.getAttribute(span, 'gen_ai.agent.name') || this.getAttribute(span, 'lk.agent_name');
                if (value) return value;
            }
            return this.serviceName || 'Agent';
        },

        getSessionRoomName() {
            for (const span of this.spans) {
                const value = this.getAttribute(span, 'lk.pii.room_name') || this.getAttribute(span, 'lk.room_name') || this.getAttribute(span, 'room_id') || this.getAttribute(span, 'lk.room_sid') || this.getAttribute(span, 'lk.room_id');
                if (value) return value;
            }
            return '';
        },

        // Real-time polling methods
        startPolling() {
            if (this.isPolling) return;

            this.isPolling = true;
            console.log('Starting real-time polling for synchronized trace updates');

            // Poll for new spans every 1 second (audio reloads when spans update)
            this.pollInterval = setInterval(() => {
                this.pollForSpans();
            }, 1000);
        },

        stopPolling() {
            if (!this.isPolling) return;

            console.log('Stopping real-time polling');
            this.isPolling = false;
            if (this.pollInterval) clearInterval(this.pollInterval);
            this.pollInterval = null;
        },

        isConversationComplete(data) {
            const rootSpan = data.spans.find(s => s._normalized?.category === 'root');
            return Boolean(rootSpan?.timing?.end_time_unix_nano);
        },

        isTraceAbandoned(data) {
            if (!data.last_span_time) return false;
            const lastSpanMs = Number(data.last_span_time) / 1_000_000;
            const tenMinutesMs = 10 * 60 * 1000;
            return (Date.now() - lastSpanMs) > tenMinutesMs;
        },

        async pollForSpans() {
            if (!this.isPolling || this.fetchingTrace) return;
            this.fetchingTrace = true;
            try {
                const response = await fetch(`/api/sessions/${this.sessionId}/trace`);
                if (!response.ok) throw new Error(`HTTP ${response.status}`);

                const data = await response.json();
                if (!this.isPolling) return;
                this.consecutiveErrors = 0;

                const audioMayHaveChanged = this.applyTraceSnapshot(data);
                if (this.isConversationComplete(data) || this.isTraceAbandoned(data)) {
                    this.stopPolling();
                }
                if (audioMayHaveChanged) {
                    await this.reloadAudioIfNotPlaying();
                }
            } catch (error) {
                console.error('Error polling for spans:', error);
                this.consecutiveErrors++;
                if (this.consecutiveErrors >= 3) {
                    this.stopPolling();
                }
            } finally {
                this.fetchingTrace = false;
            }
        }
    };
}
