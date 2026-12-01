(() => {
  const root = document.querySelector('[data-timer]');
  if (!root) return;
  const id = encodeURIComponent(root.dataset.childId);
  const csrf = document.querySelector('meta[name="csrf-token"]').content;
  const remaining = root.querySelector('[data-remaining]');
  const stateLabel = root.querySelector('[data-state]');
  const caption = root.querySelector('[data-caption]');
  const ring = root.querySelector('[data-ring]');
  const syncMessage = root.querySelector('[data-sync]');
  const note = root.querySelector('[data-timer-note]');
  const start = root.querySelector('[data-action="start"]');
  const pause = root.querySelector('[data-action="pause"]');
  const screenChoice = root.querySelector('[data-screen-choice]');
  const screenOptions = root.querySelectorAll('input[name="screen"]');
  const screenStatus = root.querySelector('[data-screen-status]');
  const rewards = root.querySelector('[data-rewards]');
  const rewardMessage = root.querySelector('[data-reward-message]');
  let snapshot = null;
  let receivedAt = 0;
  let synced = false;
  let busy = false;
  let pollInFlight = false;
  let generation = 0;
  let actionMessage = '';
  let selectedScreen = null;

  function acceptStatus(data) {
    if (!data || String(data.child_id) !== String(root.dataset.childId) ||
        !['idle', 'running', 'paused', 'expired'].includes(data.state) ||
      !['tv', 'ipad'].includes(data.screen) ||
        typeof data.remaining_seconds !== 'number' || !Number.isFinite(data.remaining_seconds) ||
        typeof data.total_seconds !== 'number' || !Number.isFinite(data.total_seconds) ||
        data.remaining_seconds < 0 || data.total_seconds < 0) {
      throw new Error('The server returned an invalid timer status.');
    }
    if (data.state === 'running' || (snapshot && snapshot.state === 'running')) selectedScreen = null;
    snapshot = data;
    receivedAt = performance.now();
    synced = true;
  }

  function render() {
    if (!snapshot) {
      start.disabled = true;
      pause.disabled = true;
      screenChoice.disabled = true;
      rewards.disabled = busy;
      syncMessage.textContent = 'Couldn’t sync. Retrying automatically; controls are unavailable.';
      syncMessage.classList.add('is-error');
      return;
    }
    const elapsed = snapshot.state === 'running' ? Math.max(0, (performance.now() - receivedAt) / 1000) : 0;
    const seconds = Math.max(0, snapshot.remaining_seconds - elapsed);
    const whole = Math.ceil(seconds);
    const hours = Math.floor(whole / 3600);
    const minutes = Math.floor((whole % 3600) / 60);
    const secs = whole % 60;
    remaining.textContent = `${String(hours).padStart(2, '0')}:${String(minutes).padStart(2, '0')}:${String(secs).padStart(2, '0')}`;
    const percent = snapshot.total_seconds > 0 ? Math.max(0, Math.min(100, seconds / snapshot.total_seconds * 100)) : 0;
    ring.style.setProperty('--progress', `${percent}%`);
    ring.style.setProperty('--ring-color', percent > 50 ? '#10b981' : percent >= 15 ? '#f59e0b' : '#f43f5e');
    const estimatedZero = snapshot.state === 'running' && seconds <= 0;
    const labels = { idle: 'Ready when you are', running: 'Timer running', paused: 'Taking a break', expired: 'All done for today' };
    stateLabel.textContent = estimatedZero ? 'Checking time' : labels[snapshot.state];
    stateLabel.dataset.status = snapshot.state;
    caption.textContent = estimatedZero ? 'Waiting for server confirmation' : snapshot.state === 'running' ? 'Make it a good one!' : snapshot.state === 'expired' ? 'Time for something different' : 'Ready when you are';
    note.textContent = synced ? 'Your time is checked with the server every 5 seconds.' : 'Showing an estimate from the last successful sync.';
    const running = snapshot.state === 'running';
    screenChoice.disabled = busy || !synced || running || snapshot.state === 'expired' || seconds <= 0;
    screenOptions.forEach((option) => { option.checked = option.value === (running ? snapshot.screen : selectedScreen); });
    const screenMessage = running ? `Using ${snapshot.screen === 'tv' ? 'TV' : 'iPad'}. Pause to choose a different screen.` : 'Choose TV or iPad each time you start or resume.';
    if (screenStatus.textContent !== screenMessage) screenStatus.textContent = screenMessage;
    start.disabled = busy || !synced || running || snapshot.state === 'expired' || seconds <= 0 || !selectedScreen;
    pause.disabled = busy || !synced || snapshot.state !== 'running';
    rewards.disabled = busy;
    syncMessage.textContent = actionMessage || (synced ? 'Synced with your family’s timer' : 'Couldn’t sync. Retrying automatically; controls are unavailable.');
    syncMessage.classList.toggle('is-error', !synced || Boolean(actionMessage));
  }

  async function request(url, options = {}) {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 10000);
    try {
      const response = await fetch(url, { credentials: 'same-origin', cache: 'no-store', ...options, signal: controller.signal });
      const type = response.headers.get('content-type') || '';
      const data = type.includes('application/json') ? await response.json() : null;
      if (!response.ok) throw new Error((data && (data.error || data.message)) || `Request failed (${response.status}).`);
      if (response.redirected) throw new Error('Your session may have expired. Please reload the page.');
      return data;
    } finally {
      clearTimeout(timeout);
    }
  }

  async function sync() {
    if (pollInFlight || busy) return;
    pollInFlight = true;
    const currentGeneration = generation;
    try {
      const data = await request(`/api/status/${id}`, { headers: { Accept: 'application/json' } });
      if (currentGeneration === generation) acceptStatus(data);
    } catch (error) {
      if (currentGeneration === generation) synced = false;
    } finally {
      pollInFlight = false;
      render();
      if (currentGeneration !== generation && !busy) sync();
    }
  }

  async function post(url, payload = {}) {
    return request(url, { method: 'POST', headers: { 'Content-Type': 'application/json', Accept: 'application/json', 'X-CSRFToken': csrf }, body: JSON.stringify(payload) });
  }

  screenOptions.forEach((option) => {
    option.addEventListener('change', () => {
      if (option.checked && !screenChoice.disabled) selectedScreen = option.value;
      render();
    });
  });

  root.querySelectorAll('[data-action]').forEach((button) => {
    button.addEventListener('click', async () => {
      if (busy || button.disabled) return;
      const payload = button.dataset.action === 'start' ? { screen: selectedScreen } : {};
      if (button.dataset.action === 'start') selectedScreen = null;
      busy = true;
      generation++;
      actionMessage = '';
      render();
      try {
        await post(`/api/timer/${id}/${button.dataset.action}`, payload);
      } catch (error) {
        actionMessage = `${error.message || 'Could not update the timer.'} Checking server status.`;
      } finally {
        busy = false;
        synced = false;
        render();
        // A pre-action poll must not overwrite the result; refresh after it settles.
        if (!pollInFlight) sync();
      }
    });
  });

  rewards.addEventListener('click', async () => {
    if (busy) return;
    busy = true;
    rewardMessage.classList.remove('is-error');
    rewardMessage.textContent = 'Checking for rewards…';
    generation++;
    render();
    try {
      const data = await post(`/api/rewards/${id}/check`);
      if (!data || data.error) throw new Error(data?.error || 'The server returned an invalid reward response.');
      const credited = Number(data.credited_minutes);
      rewardMessage.textContent = `${data.message || 'Rewards checked.'}${Number.isFinite(credited) && credited > 0 ? ` (+${credited} min)` : ''}`;
    } catch (error) {
      rewardMessage.textContent = error.message || 'Could not check rewards. Please try again.';
      rewardMessage.classList.add('is-error');
    } finally {
      busy = false;
      synced = false;
      render();
      if (!pollInFlight) sync();
    }
  });

  try {
    acceptStatus(JSON.parse(document.getElementById('initial-status').textContent));
  } catch (error) {
    synced = false;
  }
  render();
  sync();
  setInterval(sync, 5000);
  setInterval(render, 250);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) sync(); });
})();