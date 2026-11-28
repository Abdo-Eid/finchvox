# LiveKit Agents + Finchvox: local observability setup

Start with the [Finchvox quickstart](https://abdo-eid.github.io/finchvox/start/overview/). The detailed instructions now live in the documentation site. The links below open their source in this checkout, so they work before the site is redeployed.

<a name="prerequisites"></a>
<a name="1-install-the-fork"></a>
<a name="2-start-finchvox-locally"></a>

## Install and start

See [Run Finchvox with Docker](../docs-site/src/content/docs/start/install.md) or [Install without Docker](../docs-site/src/content/docs/guides/python-install.md). For an editable install and a working agent, see the [runnable LiveKit example](../examples/livekit/README.md).

<a name="two-ways-to-connect"></a>
<a name="12-no-code-hookup-with-livekit_observability_url"></a>
<a name="when-livekit-uploads"></a>
<a name="things-to-know"></a>
<a name="3-add-finchvox-to-your-livekit-agent"></a>
<a name="4-what-on_session_end-does"></a>
<a name="5-if-you-already-have-an-on_session_end"></a>
<a name="6-complete-example"></a>
<a name="8-running-agent-and-finchvox-in-docker"></a>

## Connect an agent

- [Redirect SDK uploads to Finchvox](../docs-site/src/content/docs/start/connect.md) for a room agent. This does not send a second copy to LiveKit Cloud.
- [Connect with Python](../docs-site/src/content/docs/guides/python-integration.md) to keep a Cloud copy or use the terminal console. The guide covers existing session-end callbacks.
- [Run the example agent](../examples/livekit/README.md) or [connect across Docker networks](../docs-site/src/content/docs/examples/docker.md#connect-your-agent).

<a name="7-audio-replay"></a>
<a name="terminal-voice-calls-without-a-livekit-server"></a>
<a name="terminal-replay-without-installing-finchvox-in-the-agent"></a>
<a name="fully-self-hosted-livekit"></a>
<a name="livekit-cloud-while-keeping-custom-telemetry-in-finchvox"></a>
<a name="what-stays-local"></a>
<a name="about-allow_pii"></a>
<a name="11-data-directory-and-cleanup"></a>

## Recording and privacy

- [Record a terminal call](../docs-site/src/content/docs/examples/terminal-recording.md) with either integration.
- [Record room audio](../docs-site/src/content/docs/guides/python-integration.md#record-room-audio) on self-hosted LiveKit or LiveKit Cloud.
- [Understand what stays local, manage saved sessions, and check what `allow_pii` changes](../docs-site/src/content/docs/reference/data-and-privacy.md).

<a name="9-what-finchvox-recognizes-from-livekit"></a>
<a name="10-logs"></a>
<a name="what-finchvox-receives"></a>
<a name="13-troubleshooting"></a>
<a name="session-never-appears"></a>
<a name="trace-appears-but-transcript-content-is-missing"></a>
<a name="trace-appears-but-no-audio-waveformplayback"></a>
<a name="sessionreport-upload-returns-404--cannot-resolve-trace"></a>
<a name="logs-are-missing"></a>
<a name="references"></a>

## Reference and troubleshooting

- [LiveKit capture and uploads](../docs-site/src/content/docs/reference/livekit-capture.md): collector endpoints, recording matching, logs, and what appears in the trace and metrics views.
- [Troubleshooting](../docs-site/src/content/docs/guides/troubleshooting.md): missing or duplicated data and reports Finchvox cannot match.
