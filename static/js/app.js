document.querySelectorAll('[data-keypad]').forEach((form) => {
  const input = form.querySelector('input[name="pin"]');
  form.querySelectorAll('[data-key]').forEach((button) => {
    button.addEventListener('click', () => {
      const key = button.dataset.key;
      if (key === 'clear') input.value = '';
      else if (key === 'backspace') input.value = input.value.slice(0, -1);
      else input.value += key;
      input.focus();
      input.dispatchEvent(new Event('input', { bubbles: true }));
    });
  });
});

document.querySelectorAll('[data-timestamp]').forEach((element) => {
  const raw = element.dataset.timestamp;
  const value = Number(raw);
  const date = raw.trim() !== '' && Number.isFinite(value) ? new Date(value * 1000) : new Date(raw);
  if (!Number.isNaN(date.getTime())) {
    element.dateTime = date.toISOString();
    element.textContent = new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'short' }).format(date);
  }
});