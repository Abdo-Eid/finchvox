// The trace view: the span tree and waterfall, the span inspector, and span formatting.
// Mixed into sessionDetailApp() like the *_view.js files.
function traceViewMixin() {
    return {
        waterfallSpans: [],     // Flat array in display order for waterfall view
        expandedSpanIds: new Set(), // Set of span IDs that are expanded
        expansionInitialized: false, // Flag to ensure we only auto-expand on first load
        isWaterfallExpanded: false, // Global expand/collapse state for the waterfall
        showAllSpans: window.FinchvoxPreferences.load().showAllSpans, // Also list spans the adapter marks hidden
        selectedSpan: null,      // Span shown in the details panel
        highlightedSpan: null,   // Span highlighted in the waterfall (for keyboard navigation)
        hoveredSpan: null,       // Span being hovered over (for chunk highlighting)
        chunkHoveredSpan: null,  // Span hovered from chunk (applies .selected to waterfall)
        isPanelOpen: false,      // Controls panel visibility and transitions

        // Copy state
        spanCopied: false,

        isSpanShownInTree(span) {
            return this.showAllSpans || !span._normalized?.hidden;
        },

        // The nearest ancestor shown in the tree, so hiding a wrapper span
        // (LiveKit's job_entrypoint or llm_node) moves its children up a level.
        shownParentId(span, spansById) {
            const visited = new Set();
            let parent = spansById.get(span.parent_span_id_hex);
            while (parent && !this.isSpanShownInTree(parent) && !visited.has(parent.span_id_hex)) {
                visited.add(parent.span_id_hex);
                parent = spansById.get(parent.parent_span_id_hex);
            }
            return parent && this.isSpanShownInTree(parent) ? parent.span_id_hex : null;
        },

        buildSpanHierarchy() {
            const childrenMap = {};
            const rootSpans = [];
            const spansById = new Map(this.spans.map(s => [s.span_id_hex, s]));

            this.spans.filter(span => this.isSpanShownInTree(span)).forEach(span => {
                const parentId = this.shownParentId(span, spansById);

                if (!parentId) {
                    rootSpans.push(span);
                } else {
                    if (!childrenMap[parentId]) childrenMap[parentId] = [];
                    childrenMap[parentId].push(span);
                }
            });

            Object.values(childrenMap).forEach(children => {
                children.sort((a, b) => a.startMs - b.startMs);
            });
            rootSpans.sort((a, b) => a.startMs - b.startMs);

            return { childrenMap, rootSpans };
        },

        flattenSpanTree(rootSpans, childrenMap) {
            const result = [];

            const traverse = (span, depth) => {
                span.depth = depth;
                span.children = childrenMap[span.span_id_hex] || [];
                span.childCount = span.children.length;
                result.push(span);

                if (this.expandedSpanIds.has(span.span_id_hex)) {
                    span.children.forEach(child => traverse(child, depth + 1));
                }
            };

            rootSpans.forEach(span => traverse(span, 0));
            return result;
        },

        initializeDefaultExpansion(childrenMap) {
            if (this.expansionInitialized) return false;

            let addedExpansions = false;
            this.spans
                .filter(span => ['root', 'turn'].includes(span._normalized?.category))
                .forEach(span => {
                    const children = childrenMap[span.span_id_hex] || [];
                    if (children.length > 0 && !this.expandedSpanIds.has(span.span_id_hex)) {
                        this.expandedSpanIds.add(span.span_id_hex);
                        addedExpansions = true;
                    }
                });

            this.expansionInitialized = true;
            this.isWaterfallExpanded = false;
            return addedExpansions;
        },

        buildWaterfallTree() {
            const { childrenMap, rootSpans } = this.buildSpanHierarchy();
            this.initializeDefaultExpansion(childrenMap);
            this.waterfallSpans = this.flattenSpanTree(rootSpans, childrenMap);
        },

        toggleSpanExpansion(span) {
            if (span.childCount === 0) {
                // No children, just select the span
                this.selectSpan(span);
                return;
            }

            // Toggle expansion state
            if (this.expandedSpanIds.has(span.span_id_hex)) {
                this.expandedSpanIds.delete(span.span_id_hex);
            } else {
                this.expandedSpanIds.add(span.span_id_hex);
            }

            // Rebuild the waterfall tree
            this.buildWaterfallTree();
        },

        toggleWaterfallExpansion() {
            if (this.isWaterfallExpanded) {
                this.collapseAll();
            } else {
                this.expandAll();
            }
        },

        expandAll() {
            const { childrenMap } = this.buildSpanHierarchy();
            Object.keys(childrenMap).forEach(spanId => this.expandedSpanIds.add(spanId));

            this.isWaterfallExpanded = true;
            this.buildWaterfallTree();
        },

        collapseAll() {
            const { childrenMap } = this.buildSpanHierarchy();
            this.expandedSpanIds.clear();

            this.spans.forEach(span => {
                if (span._normalized?.category === 'root' && childrenMap[span.span_id_hex]) {
                    this.expandedSpanIds.add(span.span_id_hex);
                }
            });

            this.isWaterfallExpanded = false;
            this.buildWaterfallTree();
        },

        hasHiddenSpans() {
            return this.spans.some(span => span._normalized?.hidden);
        },

        toggleShowAllSpans() {
            this.showAllSpans = !this.showAllSpans;
            if (this.showAllSpans) {
                // Open the wrapper spans that appear, so the spans already
                // listed stay visible beneath them.
                const { childrenMap } = this.buildSpanHierarchy();
                this.spans
                    .filter(span => span._normalized?.hidden && childrenMap[span.span_id_hex])
                    .forEach(span => this.expandedSpanIds.add(span.span_id_hex));
            }
            this.buildWaterfallTree();
        },


        getSpanTypes() {
            const typeInfo = new Map();

            this.spans.forEach(span => {
                if (span._normalized?.hidden) return;

                const displayName = span._normalized?.display_name || span.name.toUpperCase();
                const sortOrder = span._normalized?.sort_order;
                const category = span._normalized?.category || 'other';

                if (!typeInfo.has(displayName)) {
                    typeInfo.set(displayName, { sortOrder, category });
                }
            });

            const categoryOrder = ['root', 'turn', 'stt', 'llm', 'tool', 'handoff', 'tts', 'transport', 'other'];

            return [...typeInfo.entries()]
                .sort((a, b) => {
                    const [nameA, infoA] = a;
                    const [nameB, infoB] = b;

                    if (infoA.sortOrder !== undefined && infoB.sortOrder !== undefined) {
                        return infoA.sortOrder - infoB.sortOrder;
                    }
                    if (infoA.sortOrder !== undefined) return -1;
                    if (infoB.sortOrder !== undefined) return 1;

                    const catIndexA = categoryOrder.indexOf(infoA.category);
                    const catIndexB = categoryOrder.indexOf(infoB.category);
                    if (catIndexA !== catIndexB) {
                        return catIndexA - catIndexB;
                    }
                    return nameA.localeCompare(nameB);
                })
                .map(([name]) => name);
        },

        getSpansByType(type) {
            return this.spans
                .filter(s => !s._normalized?.hidden && (s._normalized?.display_name || s.name.toUpperCase()) === type)
                .sort((a, b) => a.startMs - b.startMs);
        },

        shouldHideLabel(span) {
            const totalDuration = this.maxTime - this.minTime;
            if (totalDuration === 0) return false;

            const spans = this.getSpansByType(span.name);
            const spanIndex = spans.findIndex(s => s.span_id_hex === span.span_id_hex);
            if (spanIndex === -1) return false;

            const minWidthForInternalLabel = 4;
            const labelOverflowBuffer = 4;

            const widthPercent = (span.durationMs / totalDuration) * 100;
            const labelOverflows = widthPercent < minWidthForInternalLabel;

            if (!labelOverflows) return false;

            if (spanIndex < spans.length - 1) {
                const next = spans[spanIndex + 1];
                const endPercent = ((span.endMs - this.minTime) / totalDuration) * 100;
                const nextStartPercent = ((next.startMs - this.minTime) / totalDuration) * 100;
                const gap = nextStartPercent - endPercent;

                if (gap < labelOverflowBuffer) {
                    return true;
                }
            }

            return false;
        },

        getTimelineBarStyle(span) {
            const totalDuration = this.maxTime - this.minTime;
            if (!Number.isFinite(span.startMs)) {
                return { visibility: 'hidden', left: '0%', width: '0%', isShort: true };
            }
            if (!Number.isFinite(totalDuration) || totalDuration <= 0) {
                return { left: '0%', width: '0.15%', isShort: true };
            }
            const startPercent = ((span.startMs - this.minTime) / totalDuration) * 100;
            const durationPercent = (span.durationMs / totalDuration) * 100;
            let widthPercent = Math.max(durationPercent, 0.15);

            const spans = this.getSpansByType(span.name);
            const spanIndex = spans.findIndex(s => s.span_id_hex === span.span_id_hex);
            if (spanIndex !== -1 && spanIndex < spans.length - 1) {
                const nextSpan = spans[spanIndex + 1];
                const spanEndMs = span.startMs + span.durationMs;
                const gapMs = nextSpan.startMs - spanEndMs;
                const gapPercent = (gapMs / totalDuration) * 100;
                if (gapPercent < 0.3) {
                    widthPercent = Math.max(widthPercent - 0.3, 0.15);
                }
            }

            return {
                left: `${startPercent}%`,
                width: `${widthPercent}%`,
                isShort: durationPercent < 2
            };
        },

        getTimelineBarClasses(span) {
            const style = this.getTimelineBarStyle(span);
            const cssClass = span._normalized?.css_class || `bar-${span.name}`;
            return {
                [cssClass]: true,
                'short-bar': style.isShort
            };
        },

        getExpandButtonStyle(span) {
            const barStyle = this.getTimelineBarStyle(span);
            const startPercent = parseFloat(barStyle.left);

            // Position button 26px to the left of the bar (16px button + 10px gap)
            // But ensure it doesn't go below 2px from the left edge
            if (startPercent < 3) {
                // For spans starting near 0%, position button at the start of the timeline (2px)
                return {
                    left: '2px'
                };
            }

            return {
                left: `calc(${startPercent}% - 26px)`
            };
        },

        handleRowClick(span) {
            this.selectSpan(span, true);
        },

        navigateSpan(direction) {
            if (this.waterfallSpans.length === 0) return;

            const panelWasOpen = this.selectedSpan !== null;
            const currentSpan = this.highlightedSpan || this.selectedSpan;

            let targetSpan;
            if (!currentSpan) {
                targetSpan = direction === 1
                    ? this.waterfallSpans[0]
                    : this.waterfallSpans[this.waterfallSpans.length - 1];
            } else {
                const currentIndex = this.waterfallSpans.findIndex(
                    s => s.span_id_hex === currentSpan.span_id_hex
                );
                const targetIndex = currentIndex + direction;
                if (targetIndex < 0 || targetIndex >= this.waterfallSpans.length) return;
                targetSpan = this.waterfallSpans[targetIndex];
            }

            this.highlightedSpan = targetSpan;
            if (panelWasOpen) {
                this.selectedSpan = targetSpan;
            }
            this.navigateToSpan(targetSpan);
        },

        navigateToNextSpan() {
            this.navigateSpan(1);
        },

        navigateToPreviousSpan() {
            this.navigateSpan(-1);
        },

        navigateToSpan(span) {
            // Show hover marker at span position (visual feedback only)
            this.showMarkerAtSpan(span);

            // Scroll the span into view
            setTimeout(() => {
                this.scrollSpanIntoView(span);
            }, 0);
        },

        seekToSpan(span) {
            this.showMarkerAtSpan(span);
            this.seekAudioToTimestamp(span.startMs);

            // Scroll the span into view
            setTimeout(() => {
                this.scrollSpanIntoView(span);
            }, 0);
        },

        selectSpan(span, shouldSeekAudio = false) {
            const panelWasOpen = this.isPanelOpen;

            // Update selected span content (doesn't trigger transition)
            this.selectedSpan = span;
            this.highlightedSpan = span;  // Keep highlight in sync when clicking

            // Open panel if not already open (triggers transition only when opening)
            if (!panelWasOpen && span) {
                this.isPanelOpen = true;
            }

            // Seek audio to span start time if requested
            if (shouldSeekAudio) {
                this.seekToSpan(span);
            }

            // If panel state changed (opened), refresh marker position after transition
            if (!panelWasOpen && span) {
                setTimeout(() => {
                    this.refreshMarkerPosition();
                }, 350); // Wait for CSS transition (0.3s) + small buffer
            }

            if (span && this.selectedView === 'trace') {
                this.updateUrlWithSpan(span);
            }
        },

        closePanel() {
            this.isPanelOpen = false;  // Triggers close transition
            this.selectedSpan = null;  // Clear panel content
            this.clearSpanFromUrl();
            // Refresh marker position after panel closes
            setTimeout(() => {
                this.refreshMarkerPosition();
            }, 350); // Wait for CSS transition (0.3s) + small buffer
        },

        scrollSpanIntoView(span) {
            // Find the DOM element for this span
            const spanElement = document.querySelector(`[data-span-id="${span.span_id_hex}"]`);
            if (spanElement) {
                // Use native scrollIntoView with center alignment
                // This automatically handles edge cases (top/bottom boundaries)
                spanElement.scrollIntoView({
                    behavior: 'smooth',
                    // block: 'center',
                    inline: 'nearest'
                });
            }
        },

        handleSpanClick(span, event) {
            this.selectSpan(span, true);
        },

        formatSpanDuration(span) {
            // Format span duration using unified formatter
            if (!span || span.durationMs === null) return '';
            return formatDuration(span.durationMs);
        },

        formatRelativeStartTime(span) {
            // Format relative start time using unified formatter
            if (!span) return '';
            const relativeMs = span.timing ? span.timing.relative_time_ms : span.startMs - this.minTime;
            return relativeMs === null ? '' : formatDuration(relativeMs);
        },

        formatTimestamp(nanos) {
            if (!nanos) return '';
            const date = new Date(Number(nanos) / 1_000_000);
            return date.toISOString().replace('T', ' ').substring(0, 23);
        },

        formatAttributesArray(attributes) {
            if (!attributes) return '{}';
            const attrs = {};
            attributes.forEach(attr => {
                if (!attr?.value) return;
                for (const valueKey of ['string_value', 'int_value', 'double_value', 'bool_value', 'bytes_value', 'array_value', 'kvlist_value']) {
                    if (Object.prototype.hasOwnProperty.call(attr.value, valueKey)) {
                        attrs[attr.key] = attr.value[valueKey];
                        break;
                    }
                }
            });
            return JSON.stringify(attrs, null, 2);
        },

        formatAttributes(span) {
            return this.formatAttributesArray(span?.attributes);
        },

        formatResourceAttributes(span) {
            return this.formatAttributesArray(span?.resource?.attributes);
        },

        getTranscriptText(span) {
            if (!span) return '';
            if (span._normalized?.transcript) {
                return span._normalized.transcript;
            }
            if (!span.attributes) return '';
            const transcriptAttr = span.attributes.find(attr => attr.key === 'transcript');
            if (!transcriptAttr) return '';
            return transcriptAttr.value.string_value || '';
        },

        getOutputText(span) {
            if (!span) return '';
            if (span._normalized?.output_text) {
                return span._normalized.output_text;
            }
            if (!span.attributes) return '';
            const outputAttr = span.attributes.find(attr => attr.key === 'output');
            if (!outputAttr) return '';
            return outputAttr.value.string_value || '';
        },

        getTurnUserTranscript(span) {
            if (!span || span.name !== 'turn') return '';
            const sttChildren = this.getChildSpansByName(span, 'stt');
            return this.collectTextFromSpans(sttChildren, s => this.getTranscriptText(s));
        },

        getTurnBotText(span) {
            if (!span || span.name !== 'turn') return '';
            const llmChildren = this.getChildSpansByName(span, 'llm');
            return this.collectTextFromSpans(llmChildren, s => this.getOutputText(s));
        },

        // Get a specific attribute value
        getAttribute(span, key) {
            if (!span || !span.attributes) return null;
            const attr = span.attributes.find(a => a.key === key);
            if (!attr || !attr.value) return null;
            for (const valueKey of ['string_value', 'int_value', 'double_value', 'bool_value', 'bytes_value']) {
                if (Object.prototype.hasOwnProperty.call(attr.value, valueKey)) {
                    return attr.value[valueKey];
                }
            }
            if (attr.value.array_value?.values) {
                return attr.value.array_value.values.map(v => {
                    for (const valueKey of ['string_value', 'int_value', 'double_value', 'bool_value']) {
                        if (Object.prototype.hasOwnProperty.call(v, valueKey)) return v[valueKey];
                    }
                    return null;
                });
            }
            return null;
        },

        // Check if a specific attribute exists
        hasAttribute(span, key) {
            return this.getAttribute(span, key) !== null;
        },

        // Format a single attribute value as JSON or plain text
        formatAttributeValue(span, key) {
            const value = this.getAttribute(span, key);
            if (value === null) return '';

            // Try to parse as JSON for pretty printing
            try {
                const parsed = JSON.parse(value);
                return JSON.stringify(parsed, null, 2);
            } catch (e) {
                // If not JSON, return as plain text
                return value;
            }
        },

        getTTFB(span) {
            if (!span) return null;
            if (span._normalized?.ttfb_seconds !== null && span._normalized?.ttfb_seconds !== undefined) {
                return span._normalized.ttfb_seconds;
            }
            if (!span.attributes) return null;
            const value = this.getAttribute(span, 'metrics.ttfb');
            return value === null ? null : Number(value);
        },

        // Format TTFB value for display
        formatTTFB(span) {
            const ttfbSeconds = this.getTTFB(span);
            if (ttfbSeconds === null) return '';

            // Convert seconds to milliseconds and format
            return formatDuration(ttfbSeconds * 1000);
        },

        // Use the same span measurement as the API. Report-only events have no saved timing.
        getUserBotLatency(span) {
            const ms = span?.timing?.reply_latency_ms;
            return ms == null ? null : ms / 1000;
        },

        // Check if latency is >= 2 seconds (slow response)
        isSlowLatency(span) {
            const latencySeconds = this.getUserBotLatency(span);
            return latencySeconds !== null && latencySeconds >= this.preferences.slowReplySeconds;
        },

        // Plain text (shown with x-text), marking replies of 2 s or more as slow.
        formatUserBotLatency(span) {
            const latencySeconds = this.getUserBotLatency(span);
            if (latencySeconds === null) return '';

            const formattedTime = formatDuration(latencySeconds * 1000);
            return this.isSlowLatency(span) ? `${formattedTime} · slow` : formattedTime;
        },

        // Get interruption status from span attributes
        wasInterrupted(span) {
            if (!span) return null;
            if (span._normalized?.interrupted !== undefined && span._normalized?.interrupted !== null) {
                return Boolean(span._normalized.interrupted);
            }
            const value = this.getAttribute(span, 'turn.was_interrupted') ?? this.getAttribute(span, 'lk.interrupted');
            return value === null ? null : Boolean(value);
        },

        hasException(span) {
            if (!span) return false;
            if (typeof span._normalized?.is_error === 'boolean') return span._normalized.is_error;
            const status = span.status?.code;
            if (status === 2 || status === 'STATUS_CODE_ERROR' || status === 'ERROR') return true;
            if (this.hasAttribute(span, 'error.type') || this.getAttribute(span, 'lk.function_tool.is_error') === true) return true;
            return Boolean(span.events?.some(e => e.name === 'exception'));
        },

        getLivekitLlmInputMessages(span) {
            if (!span || !span.events) return [];

            const messageEvents = ['gen_ai.system.message', 'gen_ai.user.message', 'gen_ai.assistant.message'];
            return span.events
                .filter(e => messageEvents.includes(e.name))
                .map(e => {
                    const role = e.name.replace('gen_ai.', '').replace('.message', '');
                    const contentAttr = e.attributes?.find(a => a.key === 'content');
                    const content = contentAttr?.value?.string_value || '';
                    return { role, content };
                });
        },

        hasLivekitLlmInput(span) {
            return this.getLivekitLlmInputMessages(span).length > 0;
        },

        formatLivekitLlmInput(span) {
            const messages = this.getLivekitLlmInputMessages(span);
            return JSON.stringify(messages, null, 2);
        },

        getLivekitLlmChoice(span) {
            if (!span || !span.events) return null;

            const choiceEvent = span.events.find(e => e.name === 'gen_ai.choice');
            if (!choiceEvent) return null;

            const roleAttr = choiceEvent.attributes?.find(a => a.key === 'role');
            const contentAttr = choiceEvent.attributes?.find(a => a.key === 'content');

            return {
                role: roleAttr?.value?.string_value || 'assistant',
                content: contentAttr?.value?.string_value || ''
            };
        },

        hasLivekitLlmOutput(span) {
            return this.getLivekitLlmChoice(span) !== null;
        },

        formatLivekitLlmOutput(span) {
            const choice = this.getLivekitLlmChoice(span);
            if (!choice) return '{}';
            return JSON.stringify(choice, null, 2);
        },

        // Get raw span JSON (excluding computed properties)
        getRawSpanJSON(span) {
            if (!span) return '{}';

            // Exclude computed properties added by the frontend
            const { startMs, endMs, durationMs, depth, children, childCount, ...rawSpan } = span;

            return JSON.stringify(rawSpan, null, 2);
        },

        // Copy span JSON to clipboard with visual feedback
        async copySpanToClipboard() {
            if (!this.selectedSpan) return;

            try {
                const spanJSON = this.getRawSpanJSON(this.selectedSpan);
                await navigator.clipboard.writeText(spanJSON);

                // Visual feedback: set copied state
                this.spanCopied = true;

                // Reset after 1.5 seconds
                setTimeout(() => {
                    this.spanCopied = false;
                }, 1500);
            } catch (err) {
                console.error('Failed to copy span:', err);
            }
        },

        // Highlight span when hovering over chunk or waterfall row
        highlightSpan(span) {
            this.hoveredSpan = span;
            this.showMarkerAtSpan(span);
        },

        // Unhighlight span when leaving chunk or waterfall row
        unhighlightSpan() {
            this.hoveredSpan = null;
            this.hideMarkerFromWaterfall();
        },

        // Highlight span from chunk hover (also applies .selected to waterfall)
        highlightSpanFromChunk(span) {
            this.hoveredSpan = span;
            this.chunkHoveredSpan = span;
            this.showMarkerAtSpan(span);
        },

        // Unhighlight span when leaving chunk
        unhighlightSpanFromChunk() {
            this.hoveredSpan = null;
            this.chunkHoveredSpan = null;
            this.hideMarkerFromWaterfall();
        },

        handleChunkClick(span) {
            this.selectSpan(span, true);
        },

        getSpanDisplayName(span) {
            if (!span) return '';
            if (span._normalized?.event_kind === 'tool') {
                return span._normalized?.tool_name || this.getAttribute(span, 'gen_ai.tool.name') || this.getAttribute(span, 'lk.function_tool.name') || 'Tool call';
            }
            if (span._normalized?.event_kind === 'handoff') return 'Agent handoff';
            return span._normalized?.display_name || (span.name || 'span').replaceAll('_', ' ');
        },

        getSpanSubtitle(span) {
            if (!span) return '';
            const category = span._normalized?.category;
            if (category === 'llm') {
                return this.getAttribute(span, 'gen_ai.response.model') || this.getAttribute(span, 'gen_ai.request.model') || this.getAttribute(span, 'gen_ai.provider.name') || '';
            }
            if (category === 'tool') {
                return span._normalized?.tool_call_id || this.getAttribute(span, 'gen_ai.tool.call.id') || '';
            }
            if (category === 'handoff') {
                const from = span._normalized?.previous_agent_label || this.getAttribute(span, 'lk.previous_agent_label');
                const to = span._normalized?.agent_label || this.getAttribute(span, 'lk.agent_label') || this.getAttribute(span, 'gen_ai.agent.name');
                return [from, to].filter(Boolean).join(' → ');
            }
            if (category === 'turn' && this.getUserBotLatency(span) !== null) {
                return `Response ${this.formatUserBotLatency(span)}`;
            }
            return '';
        },

        getTraceTicks(count = 7) {
            const totalMs = this.maxTime - this.minTime;
            if (!Number.isFinite(totalMs) || totalMs <= 0 || count < 2) return [];
            return Array.from({ length: count }, (_, index) => {
                const percent = (index / (count - 1)) * 100;
                const relativeMs = totalMs * (index / (count - 1));
                return { percent, label: formatDuration(relativeMs) };
            });
        },

        getTraceErrorCount() {
            return this.spans.filter(span => this.hasException(span)).length;
        },

        getTraceRowClass(span) {
            if (this.hasException(span)) return 'trace-row-error';
            if (span._normalized?.event_kind === 'tool') return 'trace-row-tool';
            if (span._normalized?.event_kind === 'handoff') return 'trace-row-handoff';
            return '';
        },

        getImportantAttributes(span) {
            if (!span) return [];
            const preferred = [
                'gen_ai.operation.name', 'gen_ai.provider.name', 'gen_ai.request.model', 'gen_ai.response.model',
                'gen_ai.usage.input_tokens', 'gen_ai.usage.output_tokens', 'gen_ai.response.time_to_first_chunk',
                'lk.response.ttft', 'lk.response.ttfb', 'lk.e2e_latency', 'lk.transcription_delay', 'lk.end_of_turn_delay',
                'lk.on_user_turn_completed_delay', 'lk.speech.queue_wait', 'lk.interrupted', 'lk.interruption.source', 'lk.playout.position',
                'lk.agent_label', 'lk.previous_agent_label', 'lk.agent_name', 'lk.generation_id', 'lk.parent_generation_id', 'lk.generation_count', 'lk.speech_id',
                'lk.transcript_confidence', 'lk.eou.probability', 'lk.eou.outcome', 'lk.eou.source', 'lk.eou.detection_delay',
                'lk.pii.room_name', 'room_id', 'job_id', 'lk.room_sid', 'lk.job_id', 'lk.participant_id', 'lk.pii.participant_identity',
                'lk.provider_request_ids', 'lk.retry_count', 'lk.fallback.label', 'lk.fallback.index', 'lk.fallback.recovery', 'lk.tts.label',
                'lk.eou.language', 'lk.eou.from_cache', 'lk.eou.wait_duration', 'lk.eou.rearm_count', 'lk.is_interruption', 'lk.interruption.probability',
                'lk.blocking.duration', 'lk.blocking.severity', 'lk.blocking.task', 'lk.blocking.gc_time', 'lk.blocking.cpu_time',
                'lk.job.dispatch_latency', 'lk.dispatch_id', 'lk.close_reason', 'lk.disconnect_reason', 'lk.amd.category', 'lk.amd.reason',
                'gen_ai.tool.name', 'gen_ai.tool.call.id', 'lk.function_tool.name', 'lk.function_tool.is_error',
                'error.type'
            ];
            const result = [];
            if (span.service_name) result.push({ key: 'service.name', value: span.service_name });
            if (span.service_version) result.push({ key: 'service.version', value: span.service_version });
            preferred.forEach(key => {
                const value = this.getAttribute(span, key);
                if (value !== null && value !== undefined && value !== '') result.push({ key, value });
            });
            return result;
        },

        formatInspectorValue(value) {
            if (typeof value === 'string') {
                try { return JSON.stringify(JSON.parse(value), null, 2); } catch (_) { return value; }
            }
            if (typeof value === 'object') return JSON.stringify(value, null, 2);
            return String(value);
        },

        getSpanErrors(span) {
            if (!span) return [];
            const errors = [];
            if (span._normalized?.error_message) errors.push(span._normalized.error_message);
            if (span.status?.message) errors.push(span.status.message);
            (span.events || []).filter(e => e.name === 'exception').forEach(event => {
                const attrs = event.attributes || [];
                const message = attrs.find(a => a.key === 'exception.message')?.value?.string_value;
                const type = attrs.find(a => a.key === 'exception.type')?.value?.string_value;
                errors.push(message || type || 'Exception');
            });
            return [...new Set(errors.filter(Boolean))];
        },

        getChildErrors(span) {
            if (!span?.span_id_hex) return [];
            const byParent = new Map();
            this.spans.forEach(candidate => {
                const parent = candidate.parent_span_id_hex || '';
                if (!byParent.has(parent)) byParent.set(parent, []);
                byParent.get(parent).push(candidate);
            });

            const result = [];
            const seen = new Set([span.span_id_hex]);
            const stack = [...(byParent.get(span.span_id_hex) || [])];
            while (stack.length) {
                const child = stack.shift();
                if (seen.has(child.span_id_hex)) continue;
                seen.add(child.span_id_hex);
                if (this.hasException(child)) {
                    const errors = this.getSpanErrors(child);
                    result.push({
                        span_id: child.span_id_hex,
                        name: this.getSpanDisplayName(child),
                        message: errors[0] || child._normalized?.error_message || 'Child span failed',
                    });
                }
                stack.push(...(byParent.get(child.span_id_hex) || []));
            }
            return result;
        },

        getSpanTimingMetrics(span) {
            if (!span) return [];
            const timing = span.timing || {};
            const category = span._normalized?.category;
            const playback = this.getAttribute(span, 'lk.playback_latency');
            const entries = [
                ['e2e', 'E2E', timing.reply_latency_ms],
                ['transcription', 'STT', timing.transcription_delay_ms],
                ['endpointing', 'EOU (incl. STT)', timing.end_of_turn_delay_ms],
                ['turn_hook', 'Turn hook', timing.turn_hook_ms],
                ['queue', 'Queue', timing.queue_wait_ms],
                ['llm_ttft', 'LLM TTFT', category === 'llm' ? timing.first_output_ms : null],
                ['tts_ttfb', 'TTS TTFB', category === 'tts' ? timing.first_output_ms : null],
                ['playback', 'Playback', playback == null || playback === '' ? null : Number(playback) * 1000],
            ];
            return entries.flatMap(([key, label, ms]) => {
                if (!Number.isFinite(ms)) return [];
                return [{ key, label, value: this.formatStageMs(key, ms) }];
            });
        },

        // Only tts_request carries the text sent to speech; its wrappers never do.
        isSpeechRequestWithoutText(span) {
            return span?.name === 'tts_request' && !this.getPrimarySpanText(span);
        },

        getPrimarySpanText(span) {
            if (!span) return '';
            return span._normalized?.transcript || span._normalized?.output_text || span._normalized?.tool_output || span._normalized?.tool_arguments || '';
        },

        expandToSpan(span) {
            if (!this.isSpanShownInTree(span)) this.showAllSpans = true;
            let currentSpanId = span.parent_span_id_hex;
            const seen = new Set([span.span_id_hex]);
            while (currentSpanId && !seen.has(currentSpanId)) {
                seen.add(currentSpanId);
                const parent = this.spans.find(s => s.span_id_hex === currentSpanId);
                if (!parent) break;
                this.expandedSpanIds.add(parent.span_id_hex);
                currentSpanId = parent.parent_span_id_hex;
            }
            this.buildWaterfallTree();
        },

        openCitedSpan() {
            const [view, query] = window.location.hash.split('?');
            if (view !== '#trace') return;
            const spanId = new URLSearchParams(query).get('span');
            const span = spanId && this.spans.find(s => s.span_id_hex === spanId);
            if (!span) return;
            this.closeLogPanel();
            this.selectedView = 'trace';
            this.expandToSpan(span);
            this.selectSpan(span, true);
        },

        updateUrlWithSpan(span) {
            const baseHash = this.selectedView;
            const newHash = span ? `${baseHash}?span=${encodeURIComponent(span.span_id_hex)}` : baseHash;
            history.replaceState(null, '', `#${newHash}`);
        },

        clearSpanFromUrl() {
            history.replaceState(null, '', `#${this.selectedView}`);
        },

        jumpToSpanFromLog() {
            if (!this.selectedLog?.span_id_hex) return;

            const span = this.spans.find(s => s.span_id_hex === this.selectedLog.span_id_hex);
            if (!span) return;

            this.closeLogPanel();
            this.expandToSpan(span);
            this.selectedView = 'trace';
            this.selectSpan(span, true);
            this.updateUrlWithSpan(span);
        }
    };
}
