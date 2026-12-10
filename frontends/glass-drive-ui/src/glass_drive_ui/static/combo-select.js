/* A choice you can type into: typing narrows the choices (each word, in any order, accents ignored), the arrows move,
   Enter chooses and Escape puts back what was chosen. The select stays in the page as the value, so everything that
   reads or sets it keeps working. At most eight choices show at once, so the list never needs a scroll bar of its own. */
const LIMIT = 8;
let made = 0;
const plain = (text) => String(text || '').normalize('NFD').replace(/\p{M}/gu, '').toLocaleLowerCase();

export function comboSelect(select) {
  const id = `combo-${++made}`;
  const box = document.createElement('div'); box.className = 'combo';
  const input = document.createElement('input'); input.type = 'text'; input.className = 'combo-input';
  input.id = select.id ? `${select.id}-type` : id; input.autocomplete = 'off'; input.spellcheck = false;
  input.setAttribute('role', 'combobox'); input.setAttribute('aria-autocomplete', 'list');
  input.setAttribute('aria-expanded', 'false'); input.setAttribute('aria-controls', `${id}-list`);
  const list = document.createElement('ul'); list.className = 'combo-list'; list.id = `${id}-list`;
  list.setAttribute('role', 'listbox'); list.hidden = true;
  const label = select.id ? document.querySelector(`label[for="${select.id}"]`) : null;
  if (label) label.htmlFor = input.id; else input.setAttribute('aria-label', select.getAttribute('aria-label') || '');
  box.append(input, list); select.after(box);
  // The choice is made on press; the click that follows must not reach the field's label and open the list again.
  list.addEventListener('click', (event) => event.preventDefault());
  select.hidden = true; select.tabIndex = -1;
  let shown = []; let active = -1;
  const sync = () => { input.value = select.selectedOptions[0]?.textContent || ''; input.disabled = select.disabled; };
  function mark() {
    [...list.children].forEach((item, index) => item.classList.toggle('combo-active', index === active));
    if (active >= 0) input.setAttribute('aria-activedescendant', `${id}-${active}`); else input.removeAttribute('aria-activedescendant');
  }
  function close() { list.hidden = true; active = -1; input.setAttribute('aria-expanded', 'false'); input.removeAttribute('aria-activedescendant'); }
  function choose(option) {
    if (select.value !== option.value) { select.value = option.value; select.dispatchEvent(new Event('change', { bubbles: true })); }
    sync(); close();
  }
  function open(typed) {
    const words = typed ? plain(input.value).split(' ').filter(Boolean) : [];
    const matches = [...select.options].filter((option) => !option.disabled && words.every((word) => plain(option.textContent).includes(word)));
    shown = matches.slice(0, LIMIT);
    const items = shown.map((option, index) => {
      const item = document.createElement('li'); item.id = `${id}-${index}`; item.textContent = option.textContent;
      item.setAttribute('role', 'option'); item.setAttribute('aria-selected', String(option.selected));
      item.addEventListener('mousedown', (event) => { event.preventDefault(); choose(option); });
      return item;
    });
    const line = (text) => { const item = document.createElement('li'); item.className = 'combo-note'; item.setAttribute('role', 'presentation'); item.textContent = text; return item; };
    if (!matches.length) items.push(line('Nothing by that name'));
    else if (matches.length > LIMIT) items.push(line(`${matches.length - LIMIT} more: type to narrow`));
    list.replaceChildren(...items);
    active = typed ? (shown.length ? 0 : -1) : shown.findIndex((option) => option.selected);
    list.hidden = false; input.setAttribute('aria-expanded', 'true'); mark();
  }
  input.addEventListener('focus', () => input.select());
  input.addEventListener('click', () => { if (list.hidden) open(false); });
  input.addEventListener('input', () => open(true));
  input.addEventListener('keydown', (event) => {
    if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
      event.preventDefault();
      if (list.hidden) { open(false); return; }
      if (!shown.length) return;
      active = event.key === 'ArrowDown' ? (active + 1) % shown.length : (active <= 0 ? shown.length - 1 : active - 1);
      mark();
    } else if (event.key === 'Enter' && !list.hidden) {
      event.preventDefault(); if (shown[active]) choose(shown[active]);
    } else if (event.key === 'Escape' && !list.hidden) {
      event.preventDefault(); sync(); close();
    }
  });
  input.addEventListener('blur', () => { sync(); close(); });
  // Choices that arrive later (loaded from the server) or a value set by the page show at once.
  new MutationObserver(sync).observe(select, { childList: true, subtree: true, attributes: true });
  select.addEventListener('change', sync);
  sync();
  return { sync };
}
