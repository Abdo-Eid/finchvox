// The audio player: waveform, playback controls, timeline labels, the hover marker,
// and revealing the row at a clicked waveform time. Mixed into sessionDetailApp()
// like the *_view.js files.
function audioPlayerMixin() {
    return {
        // Audio state
        audioPlayer: null,
        // A getter's result is made reactive by Alpine, even with a frozen holder.
        getAudioPlayer() { return this.audioPlayer?.instance ?? null; },
        playing: false,
        currentTime: 0,
        duration: 0,
        audioStartMs: null,
        audioError: false,
        audioErrorMessage: 'Audio unavailable',
        revealedFeedIndex: null, // Transcript row shown for the last waveform click

        // Hover marker state
        hoverMarker: {
            visible: false,
            time: 0,
            source: null  // 'waveform' or 'waterfall'
        },

        // Waveform colours from the current theme (CSS variables in app.css).
        getWaveColors() {
            const token = window.FinchvoxPreferences.cssToken;
            return {
                user: {
                    waveColor: token('--span-stt', '#c8d0eb'),
                    progressColor: token('--span-stt-progress', '#8e9ac8'),
                },
                agent: {
                    waveColor: token('--wave-agent', '#a855f7'),
                    progressColor: token('--wave-agent-progress', '#7c3aed'),
                },
            };
        },

        initAudioPlayer() {
            // Only initialize if not already created
            if (this.getAudioPlayer()) {
                return;
            }

            const colors = this.getWaveColors();
            const player = WaveSurfer.create({
                container: '#waveform',
                waveColor: colors.agent.waveColor,
                progressColor: colors.agent.progressColor,
                cursorColor: '#ffffff',
                height: 40,
                barWidth: 2,
                barGap: 1,
                barRadius: 2,
                normalize: true,
                backend: 'WebAudio',
                // Channel 0 is the user, channel 1 the agent.
                splitChannels: [colors.user, colors.agent]
            });
            // Native player state/signals must not be wrapped in Alpine's proxies.
            this.audioPlayer = Object.freeze({ instance: player });

            // Event listeners
            player.on('play', () => { this.playing = true; });
            player.on('pause', () => { this.playing = false; });
            player.on('timeupdate', (time) => { this.currentTime = time; });
            // Only a click or drag on the waveform, not playback or seeks from the views.
            player.on('interaction', (time) => this.revealAtAudioTime(time));
            player.on('ready', () => {
                this.duration = player.getDuration();
                console.log('Audio ready, duration:', this.duration);

                // Clear error state when audio loads successfully
                if (this.audioError) {
                    console.log('Audio loaded successfully, clearing error state');
                    this.audioError = false;
                }

                // Generate timeline markers
                this.generateTimeline();

                // Setup hover marker listeners
                this.initWaveformHover();
            });
            player.on('error', (error) => {
                console.error('Audio loading error:', error);
                this.audioError = true;
            });
            this.loadAudio(`/api/v1/sessions/${this.sessionId}/audio`);
        },

        async loadAudio(url) {
            const player = this.getAudioPlayer();
            if (!player) return;
            try {
                await player.load(url);
            } catch (error) {
                // V8 rejects superseded loads and loads aborted during teardown.
                if (error.name !== 'AbortError' && this.getAudioPlayer() === player) {
                    this.audioError = true;
                    await this.describeAudioError(player);
                }
            }
        },

        async describeAudioError(player) {
            try {
                const response = await fetch(`/api/sessions/${this.sessionId}/audio/status`);
                if (!response.ok) return;
                const status = await response.json();
                if (this.getAudioPlayer() !== player || !this.audioError) return;
                const labels = {
                    pending: 'Recording waiting for a matching trace. Reload to check again.',
                    retrying: 'Recording attachment failed. Finchvox will retry.',
                    stopped: 'Recording attachment stopped. Check the server log.',
                };
                this.audioErrorMessage = labels[status.attachment_status]
                    ?? (status.finalized || status.chunk_count
                        ? 'Recording could not be played' : 'No recording available');
            } catch {
                // Keep the generic message if the status request also fails.
            }
        },

        generateTimeline() {
            const timeline = document.getElementById('timeline');
            if (!timeline || !this.duration) return;

            timeline.innerHTML = ''; // Clear existing

            // Up to 15 equally spaced markers, about one per 70 px so labels
            // never overlap on narrow screens.
            const markerCount = Math.max(2, Math.min(15, Math.floor(timeline.clientWidth / 70)));
            const interval = this.duration / markerCount;

            // Create timeline container with relative positioning
            timeline.style.display = 'block';
            timeline.style.position = 'relative';
            timeline.style.width = '100%';
            timeline.style.height = '20px';

            for (let i = 0; i <= markerCount; i++) {
                const time = i * interval;
                const percent = (time / this.duration) * 100;

                const marker = document.createElement('div');
                marker.className = 'timeline-marker';
                marker.style.position = 'absolute';
                marker.style.left = `${percent}%`;
                marker.style.height = '20px';

                // Create tick mark
                const tick = document.createElement('div');
                tick.style.position = 'absolute';
                tick.style.left = '0';
                tick.style.bottom = '0';
                tick.style.width = '1px';
                tick.style.height = '3px';
                tick.style.backgroundColor = '#6b7280';

                // Create label
                const label = document.createElement('span');
                label.style.position = 'absolute';
                label.style.left = '0';
                label.style.top = '0';

                // Align first label left, last label right, middle labels centered
                if (i === 0) {
                    label.style.transform = 'translateX(0)';
                } else if (i === markerCount) {
                    label.style.transform = 'translateX(-100%)';
                } else {
                    label.style.transform = 'translateX(-50%)';
                }

                label.style.fontSize = '12px';
                label.style.color = '#9ca3af';
                label.style.fontFamily = 'monospace';
                label.textContent = this.formatTimelineLabel(time);

                marker.appendChild(tick);
                marker.appendChild(label);
                timeline.appendChild(marker);
            }
        },

        formatTimelineLabel(seconds) {
            // Convert seconds to milliseconds and use unified formatter with 0 decimals
            return formatDuration(seconds * 1000, 0);
        },

        togglePlay() {
            const player = this.getAudioPlayer();
            if (player) {
                player.playPause().catch(error => {
                    console.error('Audio playback error:', error);
                    if (this.getAudioPlayer() === player) this.playing = false;
                });
            }
        },

        skipBackward(seconds) {
            const player = this.getAudioPlayer();
            if (!player || !this.duration) return;

            const currentTime = player.getCurrentTime();
            const newTime = Math.max(0, currentTime - seconds);
            const progress = newTime / this.duration;

            player.seekTo(progress);
        },

        skipForward(seconds) {
            const player = this.getAudioPlayer();
            if (!player || !this.duration) return;

            const currentTime = player.getCurrentTime();
            const newTime = Math.min(this.duration, currentTime + seconds);
            const progress = newTime / this.duration;

            player.seekTo(progress);
        },

        // Redraw the time labels when the window width changes.
        initTimelineResize() {
            const timeline = document.getElementById('timeline');
            if (!timeline || this.timelineResizeObserver) return;
            let lastWidth = timeline.clientWidth;
            this.timelineResizeObserver = new ResizeObserver(() => {
                if (timeline.clientWidth === lastWidth) return;
                lastWidth = timeline.clientWidth;
                this.generateTimeline();
            });
            this.timelineResizeObserver.observe(timeline);
        },

        getAudioTime(timestampMs) {
            return (timestampMs - (this.audioStartMs ?? this.minTime)) / 1000;
        },

        seekAudioToTimestamp(timestampMs) {
            const player = this.getAudioPlayer();
            const time = this.getAudioTime(timestampMs);
            if (!player || !this.duration || player.isPlaying() || !Number.isFinite(time)) return;

            this.currentTime = Math.max(0, Math.min(this.duration, time));
            player.seekTo(this.currentTime / this.duration);
        },

        // The reverse of clicking a row: show what happened at this audio time in
        // the open view. The row that started last at or before it is revealed.
        revealAtAudioTime(time) {
            const timestampMs = (this.audioStartMs ?? this.minTime) + time * 1000;
            if (!Number.isFinite(timestampMs)) return;
            const lastAtOrBefore = (items, startOf) => {
                let found = -1;
                items.forEach((item, index) => {
                    const start = startOf(item);
                    if (Number.isFinite(start) && start <= timestampMs) found = index;
                });
                return found;
            };
            const reveal = (selector) => setTimeout(() => this.centerInView(document.querySelector(selector)), 0);

            if (this.selectedView === 'conversation') {
                // A dropped draft never played, so a moment in the audio can't point at it.
                const index = lastAtOrBefore(
                    this.getTranscriptFeedItems(),
                    item => item.message?.turn_status === 'abandoned' ? NaN : Number(item.timestamp) / 1_000_000,
                );
                this.revealedFeedIndex = index >= 0 ? index : null;
                if (index >= 0) reveal(`[data-feed-index="${index}"]`);
            } else if (this.selectedView === 'trace') {
                // The most specific span running at that time, else the last one before it.
                const running = this.waterfallSpans.filter(span => span.startMs <= timestampMs && timestampMs <= span.endMs);
                const span = running.length
                    ? running.reduce((best, candidate) => ((candidate.depth || 0) >= (best.depth || 0) ? candidate : best))
                    : this.waterfallSpans[lastAtOrBefore(this.waterfallSpans, item => item.startMs)];
                if (!span) return;
                this.highlightedSpan = span;
                reveal(`[data-span-id="${span.span_id_hex}"]`);
            } else if (this.selectedView === 'logs') {
                const visible = this.getFilteredLogs();
                const index = lastAtOrBefore(visible, log => Number(log.time_unix_nano) / 1_000_000);
                if (index < 0) return;
                this.highlightedLog = visible[index];
                reveal(`[data-log-index="${index}"]`);
            }
        },

        // Scroll an element to the middle of the part of its scroll area that the
        // sticky player and table headers leave visible.
        centerInView(element) {
            if (!element) return;
            let scroller = element.parentElement;
            while (scroller && !(scroller.scrollHeight > scroller.clientHeight
                && /(auto|scroll)/.test(getComputedStyle(scroller).overflowY))) {
                scroller = scroller.parentElement;
            }
            if (!scroller) {
                element.scrollIntoView({ behavior: 'smooth', block: 'center' });
                return;
            }
            const box = scroller.getBoundingClientRect();
            let visibleTop = box.top;
            for (const header of scroller.querySelectorAll('.sticky, .trace-header-row, thead')) {
                const rect = header.getBoundingClientRect();
                if (!header.contains(element) && rect.top <= visibleTop + 1 && rect.bottom > visibleTop) {
                    visibleTop = rect.bottom;
                }
            }
            const target = element.getBoundingClientRect();
            const middle = visibleTop + (box.bottom - visibleTop) / 2;
            scroller.scrollBy({ top: target.top + target.height / 2 - middle, behavior: 'smooth' });
        },

        showAudioMarker(timestampMs, source) {
            const time = this.getAudioTime(timestampMs);
            this.hoverMarker.time = time;
            this.hoverMarker.source = source;
            this.hoverMarker.visible = Boolean(this.duration) && time >= 0 && time <= this.duration;
        },

        formatTime(seconds) {
            // Convert seconds to milliseconds and use unified formatter
            if (!seconds) return formatDuration(0);
            return formatDuration(seconds * 1000);
        },

        // Initialize waveform hover listeners
        initWaveformHover() {
            const waveformContainer = document.getElementById('waveform');
            if (!waveformContainer) return;
            this.waveformHoverEvents?.abort();
            this.waveformHoverEvents = new AbortController();
            const options = { signal: this.waveformHoverEvents.signal };

            waveformContainer.addEventListener('mousemove', (e) => {
                const rect = waveformContainer.getBoundingClientRect();
                const x = e.clientX - rect.left;
                const percent = x / rect.width;
                const time = percent * this.duration;

                this.hoverMarker.time = time;
                this.hoverMarker.source = 'waveform';
                this.hoverMarker.visible = true;
            }, options);

            waveformContainer.addEventListener('mouseleave', () => {
                if (this.hoverMarker.source === 'waveform') {
                    this.hoverMarker.visible = false;
                }
            }, options);
        },

        // Show hover marker at span start time (called from waterfall row hover)
        showMarkerAtSpan(span) {
            this.showAudioMarker(span.startMs, 'waterfall');
        },

        // Hide hover marker (called from waterfall row leave)
        hideMarkerFromWaterfall() {
            if (this.hoverMarker.source === 'waterfall') {
                this.hoverMarker.visible = false;
            }
        },

        // Refresh hover marker position (called when waveform width changes, e.g., panel open/close)
        refreshMarkerPosition() {
            if (this.hoverMarker.visible && this.hoverMarker.source === 'waterfall') {
                // Force Alpine to recalculate by triggering a reactive update
                // We temporarily store the time value, toggle visibility, and restore
                const savedTime = this.hoverMarker.time;
                this.hoverMarker.visible = false;
                this.$nextTick(() => {
                    this.hoverMarker.time = savedTime;
                    this.hoverMarker.visible = true;
                });
            }
        },

        // Get hover marker position in pixels
        getMarkerPosition() {
            if (!this.duration || !this.hoverMarker.visible) return '32px';

            const waveform = document.getElementById('waveform');
            if (!waveform) return '32px';

            const waveformWidth = waveform.offsetWidth;
            const percent = this.hoverMarker.time / this.duration;
            const offsetInWaveform = percent * waveformWidth;
            const totalOffset = 32 + offsetInWaveform;

            return `${totalOffset}px`;
        },

        // Format hover marker time label
        getMarkerTimeLabel() {
            if (!this.hoverMarker.visible) return '';
            return this.formatTime(this.hoverMarker.time);
        },

        getErrorRegions() {
            return this.spans.filter(span => this.hasException(span)).flatMap(span => {
                const style = this.getWaveformSpanStyle(span);
                return style ? [{ span, style }] : [];
            });
        },

        getWaveformSpanStyle(span) {
            const start = Math.max(0, this.getAudioTime(span.startMs));
            const end = Math.min(this.duration, this.getAudioTime(span.endMs));
            if (!this.duration || !(start < this.duration && end >= start)) return null;
            return {
                left: `${(start / this.duration) * 100}%`,
                width: `${Math.max(0.15, ((end - start) / this.duration) * 100)}%`,
            };
        },

        getPlayheadStyle() {
            if (!this.duration || !Number.isFinite(this.currentTime)) return 'left: 0%';
            const percent = Math.max(0, Math.min(100, (this.currentTime / this.duration) * 100));
            return `left: ${percent}%`;
        },

        getTracePlayheadStyle() {
            const traceDuration = this.maxTime - this.minTime;
            if (!this.duration || traceDuration <= 0) return 'left: 0%';
            const audioOffsetMs = (this.audioStartMs ?? this.minTime) - this.minTime;
            const traceTimeMs = audioOffsetMs + this.currentTime * 1000;
            const percent = Math.max(0, Math.min(100, (traceTimeMs / traceDuration) * 100));
            return `left: ${percent}%`;
        },

        async reloadAudioIfNotPlaying() {
            const player = this.getAudioPlayer();
            if (player && !player.isPlaying()) {
                console.log('Reloading audio waveform (synchronized with spans)');
                const audioUrl = `/api/v1/sessions/${this.sessionId}/audio?t=${Date.now()}`;
                await this.loadAudio(audioUrl);
            } else if (player) {
                console.log('Audio is playing, skipping reload');
            }
        }
    };
}
