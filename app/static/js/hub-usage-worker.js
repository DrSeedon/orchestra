// The template can reach browsers before the backend restarts. Fetch this optional
// snapshot outside the page so even an expected HTTP 404 stays local to the panel.
(async () => {
    try {
        const response = await fetch('/api/usage/hub', {signal: AbortSignal.timeout(8000)});
        self.postMessage(response.ok ? await response.json() : null);
    } catch {
        self.postMessage(null);
    }
})();
