async function loadFinchvoxAccess() {
    try {
        const response = await fetch('/api/access');
        if (response.status === 401) window.location.reload();
        if (response.ok) return await response.json();
    } catch {
        // Keep maintenance controls hidden if access could not be checked.
    }
    return { operator: false };
}
