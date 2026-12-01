(() => {
  const cards = Array.from(document.querySelectorAll('[data-admin-timer]'));
  if (!cards.length) return;

  const labels = { idle: 'Ready', running: 'Running', paused: 'Paused', expired: 'Expired' };
  const formatter = new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'medium' });

  function makeTimer(card) {
    const id = card.dataset.childId;
    const remaining = card.querySelector('[data-timer-remaining]');
    const state = card.querySelector('[data-timer-state]');
    const screen = card.querySelector('[data-timer-screen]');
    const sync = card.querySelector('[data-timer-sync]');
    let snapshot = null;
    let receivedAt = 0;
    let connection = 'snapshot';
    let inFlight = false;
    let refreshPending = false;

    function accept(data) {
      if (!data || String(data.child_id) !== id ||
          !Object.prototype.hasOwnProperty.call(labels, data.state) || !['tv', 'ipad'].includes(data.screen) ||
          typeof data.remaining_seconds !== 'number' || !Number.isFinite(data.remaining_seconds) || data.remaining_seconds < 0 ||
          typeof data.total_seconds !== 'number' || !Number.isFinite(data.total_seconds) || data.total_seconds < 0 ||
          typeof data.server_time !== 'number' || !Number.isFinite(data.server_time) ||
          !Number.isFinite(new Date(data.server_time * 1000).getTime())) {
        throw new Error('Invalid timer snapshot');
      }
      snapshot = data;
      receivedAt = performance.now();
    }

    function render() {
      if (snapshot) {
        const elapsed = snapshot.state === 'running' ? Math.max(0, (performance.now() - receivedAt) / 1000) : 0;
        const seconds = Math.max(0, snapshot.remaining_seconds - elapsed);
        const whole = Math.ceil(seconds);
        const hours = Math.floor(whole / 3600);
        const minutes = Math.floor((whole % 3600) / 60);
        const secs = whole % 60;
        remaining.textContent = [hours, minutes, secs].map(value => String(value).padStart(2, '0')).join(':');
        const checking = snapshot.state === 'running' && seconds <= 0;
        state.textContent = checking ? 'Checking server' : labels[snapshot.state];
        state.dataset.status = checking ? 'checking' : snapshot.state;
        screen.hidden = snapshot.state !== 'running';
        screen.textContent = snapshot.state === 'running' ? `Active screen: ${snapshot.screen === 'tv' ? 'TV' : 'iPad'}` : '';
      }

      const lastUpdate = snapshot ? `Last server update: ${formatter.format(new Date(snapshot.server_time * 1000))}.` : 'No server update available.';
      const message = connection === 'stale' ? `${snapshot ? 'Connection lost; showing a stale estimate.' : 'Connection lost; timer status unavailable.'} ${lastUpdate} Retrying automatically.` :
        connection === 'live' ? `Connected. ${lastUpdate}` :
        snapshot ? `Server snapshot. ${lastUpdate} Connecting for updates…` : 'Connecting to the server…';
      if (sync.textContent !== message) sync.textContent = message;
      sync.classList.toggle('is-stale', connection === 'stale');
    }

    async function poll(forceRefresh = false) {
      if (inFlight) {
        if (forceRefresh) refreshPending = true;
        return;
      }
      inFlight = true;
      const controller = new AbortController();
      const timeout = setTimeout(() => controller.abort(), 4500);
      try {
        const response = await fetch(`/api/status/${encodeURIComponent(id)}`, {
          credentials: 'same-origin', cache: 'no-store', headers: { Accept: 'application/json' }, signal: controller.signal
        });
        if (!response.ok || response.redirected || !(response.headers.get('content-type') || '').includes('application/json')) {
          throw new Error('Status request failed');
        }
        accept(await response.json());
        connection = 'live';
      } catch (error) {
        connection = 'stale';
      } finally {
        clearTimeout(timeout);
        inFlight = false;
        render();
        if (refreshPending && !document.hidden) {
          refreshPending = false;
          poll();
        }
      }
    }

    try {
      accept(JSON.parse(card.querySelector('[data-initial-status]').textContent));
    } catch (error) {
      // The next poll can recover from a missing or invalid initial snapshot.
    }
    render();
    return { poll, render };
  }

  const timers = cards.map(makeTimer);
  timers.forEach(timer => timer.poll());
  setInterval(() => { if (!document.hidden) timers.forEach(timer => timer.poll()); }, 5000);
  setInterval(() => { if (!document.hidden) timers.forEach(timer => timer.render()); }, 250);
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) timers.forEach(timer => { timer.render(); timer.poll(true); });
  });
})();