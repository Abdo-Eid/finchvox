function conversationViewMixin() {
    return {
        conversationMessages: [],
        conversationEvents: [],
        conversationSource: null,
        conversationLoading: false,
        conversationError: null,

        async fetchConversation() {
            this.conversationLoading = true;
            this.conversationError = null;

            try {
                const response = await fetch(`/api/sessions/${this.sessionId}/conversation`);
                if (!response.ok) throw new Error(`HTTP ${response.status}`);

                const data = await response.json();
                this.conversationMessages = data.messages || [];
                this.conversationEvents = data.events || [];
                this.conversationSource = data.source || null;
            } catch (error) {
                console.error('Failed to load conversation:', error);
                this.conversationError = error.message;
            } finally {
                this.conversationLoading = false;
            }
        },

        formatConversationTime(timestamp) {
            if (!timestamp || !this.minTime) return '';
            const messageMs = Number(timestamp) / 1_000_000;
            const relativeMs = messageMs - this.minTime;
            return formatDuration(relativeMs);
        },

        getMessageTimestamp(message) {
            return message?.speech_start_time_unix_nano || message?.timestamp;
        },

        seekToMessage(message) {
            const timestamp = this.getMessageTimestamp(message);
            if (!timestamp) return;
            const messageMs = Number(timestamp) / 1_000_000;
            this.seekAudioToTimestamp(messageMs);
            this.showAudioMarker(messageMs, 'conversation');
        },

        hideConversationMarker() {
            if (this.hoverMarker.source === 'conversation') {
                this.hoverMarker.visible = false;
            }
        },

        loadConversationIfNeeded() {
            if (this.selectedView === 'conversation' && this.conversationMessages.length === 0) {
                this.fetchConversation();
            }
        }
    };
}
