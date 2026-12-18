// Connect page: copy buttons for the upload settings, and a notice when the
// first call (or the next one) arrives. Loaded as a file because the account
// pages allow scripts from this origin only.

document.querySelectorAll('[data-copy]').forEach(button => {
    button.addEventListener('click', async () => {
        const label = button.querySelector('[data-copy-label]');
        try {
            await navigator.clipboard.writeText(button.dataset.copy);
            label.textContent = 'Copied';
        } catch {
            // Clipboard access can be refused; select the text so Ctrl+C works.
            const range = document.createRange();
            range.selectNodeContents(button.previousElementSibling);
            window.getSelection().removeAllRanges();
            window.getSelection().addRange(range);
            label.textContent = 'Press Ctrl+C';
        }
        setTimeout(() => { label.textContent = 'Copy'; }, 2000);
    });
});

// Team page: buttons that take access away or replace a credential ask first.
document.addEventListener('submit', event => {
    const message = event.submitter?.dataset.confirm;
    if (message && !window.confirm(message)) event.preventDefault();
});

const notice = document.querySelector('[data-first-call]');

function setNotice(text, link) {
    // Keep the status dot; replace only the words after it.
    const dot = notice.querySelector('.connect-pulse');
    notice.replaceChildren(...(dot ? [dot] : []), document.createTextNode(text));
    if (link) notice.append(link);
}

async function sessionCount() {
    const response = await fetch('/api/sessions', { cache: 'no-store' });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    return response.json();
}

async function watchForCalls() {
    let initial;
    try {
        initial = (await sessionCount()).total_count;
    } catch {
        notice.hidden = true;
        return;
    }
    if (initial > 0) setNotice('Waiting for your next call…');
    const timer = setInterval(async () => {
        let data;
        try {
            data = await sessionCount();
        } catch {
            return; // Keep waiting through a brief server restart.
        }
        if (data.total_count <= initial) return;
        clearInterval(timer);
        const session = data.sessions[0];
        const link = document.createElement('a');
        link.href = `/sessions/${encodeURIComponent(session.session_id)}`;
        link.textContent = 'Open its replay';
        notice.classList.add('arrived');
        setNotice('A call arrived. ', link);
    }, 3000);
}

if (notice) watchForCalls();

const assistantForm = document.querySelector('[data-assistant-form]');
if (assistantForm) {
    const createKey = assistantForm.querySelector('button[type="submit"]');
    function updateCreateButton() {
        createKey.disabled = !assistantForm.querySelector('input[name="access"]:checked');
    }
    assistantForm.addEventListener('change', updateCreateButton);
    updateCreateButton();
}

const assistantNotice = document.querySelector('[data-assistant-key]');
if (assistantNotice) {
    const keyId = assistantNotice.dataset.assistantKey;
    const statusText = assistantNotice.lastElementChild;
    const lastUsed = document.querySelector(`[data-key-last-used="${keyId}"]`);
    const statusUrl = `/settings/assistants/status?${new URLSearchParams({ key_id: keyId })}`;
    async function checkFirstUse() {
        try {
            const response = await fetch(statusUrl, { cache: 'no-store' });
            if (response.status === 401 || response.status === 404) {
                statusText.textContent = 'This key is no longer available on this page.';
                return;
            }
            if (response.ok && (await response.json()).last_used !== null) {
                assistantNotice.classList.add('arrived');
                statusText.textContent = `It works. ${assistantNotice.dataset.assistantClient} reached Finchvox.`;
                if (lastUsed) lastUsed.textContent = 'Last used just now';
                return;
            }
        } catch {
            // A brief network failure needn't stop the status check.
        }
        setTimeout(checkFirstUse, 3000);
    }
    checkFirstUse();
}
