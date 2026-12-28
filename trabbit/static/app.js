const $ = id => document.getElementById(id);
let state, initialized = false;
function node(parent, tag, text, cls = '') {
  const el = document.createElement(tag);
  el.textContent = text;
  el.className = cls;
  parent.append(el);
  return el;
}
function size(n) {
  let unit = 0;
  while (n >= 1024 && unit < 4) { n /= 1024; unit++; }
  return Number(n.toFixed(1)) + ' ' + ['Б','КіБ','МіБ','ГіБ','ТіБ'][unit];
}
function action(parent, label, command, payload, warning = '') {
  const button = node(parent, 'button', label, warning ? 'danger' : '');
  button.disabled = (state.busy && !['start','stop'].includes(command)) || (state.dry && command !== 'unwatch');
  button.onclick = () => {
    if (!warning || confirm(warning)) post(command, payload);
  };
}
const torrentStates = {
  queuedDL: 'У черзі', stalledDL: 'Очікує даних', downloading: 'Завантажується',
  error: 'Помилка', missingFiles: 'Файли відсутні', checkingDL: 'Перевірка файлів',
  stoppedDL: 'Зупинено', pausedDL: 'Пауза', metaDL: 'Очікує метаданих'
};
$('qbit-link').addEventListener('click', () => {
  const help = $('ssh-help');
  if (help) { help.hidden = false; help.open = true; }
});
function render() {
  if (!state) return;
  $('list').replaceChildren();
  $('stats').replaceChildren();
  $('empty').textContent = '';
  if (!state.rows) {
    $('empty').textContent = 'Немає зв’язку з qBittorrent. Перевірте QBIT_HOST та дані входу.';
    return;
  }
  const sum = key => state.rows.reduce((s, r) => s + Math.max(0, r[key]), 0);
  for (const [label, value] of [
    ['Роздачі', state.rows.length], ['Обсяг із ' + state.settings.torrent_limit_gb + ' ГіБ', size(sum('size'))],
    ['Віддача ↑', size(sum('up')) + '/с'], ['Лічери', sum('leeches')]
  ]) {
    const card = node($('stats'), 'div', '');
    node(card, 'small', label);
    node(card, 'b', value);
  }
  const query = $('search').value.trim().toLowerCase();
  const filter = $('filter').value;
  for (const t of state.rows) {
    if (![t.name, 't'+t.topic, t.state, torrentStates[t.state], t.save_path].join(' ').toLowerCase().includes(query)) continue;
    if (filter === 'old' && !t.old || filter === 'active' && t.leeches <= 0 || filter === 'loading' && t.progress >= 1) continue;
    const tr = node($('list'), 'tr', '', t.old ? 'old' : '');
    const cell = text => node(tr, 'td', text);
    const name = cell('');
    topicLink(name,t);
    name.title = t.hash;
    node(name, 'small', (t.topic ? 't' + t.topic : '') + (t.old ? ' · Замінено · ' + t.note : ''));
    if (t.save_path) node(name, 'small', t.save_path);
    const status = cell(torrentStates[t.state] || t.state);
    node(status, 'small', (torrentStates[t.state] ? t.state + ' · ' : '') + (100*t.progress).toFixed(1) + '%');
    cell(size(t.size));
    node(cell(t.ratio.toFixed(2)), 'small', '↑ ' + size(t.uploaded));
    cell(t.seeds + ' / ' + t.leeches);
    node(cell('↓ ' + size(t.down) + '/с'), 'small', '↑ ' + size(t.up) + '/с');
    const controls = cell('');
    const stopped = /^(paused|stopped)/.test(t.state);
    action(controls, stopped ? 'Запустити' : 'Пауза', stopped ? 'start' : 'stop', {hash:t.hash});
    action(controls, 'Зняти', 'remove', {hash:t.hash}, 'Зняти «' + t.name + '» з qBittorrent? Файли залишаться на диску.');
  }
  if (!$('list').children.length) $('empty').textContent = state.rows.length ? 'Роздач не знайдено' :
    'У qBittorrent немає керованих роздач. Результати перевірок дивись у вкладці «Рішення».';
}
function showDecisions() {
  const labels = {
    dry_run_would_add:'Симуляція · додав би', dry_run_would_update:'Симуляція · оновив би',
    new_topic:'Пропущено · автододавання вимкнене', new_not_added:'Пропущено · нова тема',
    storage_limit:'Не вистачає ліміту', qbit_add_error:'Додавання не підтверджено',
    present:'У qBittorrent', added:'Додано', ignored:'Виключено', deleted:'Раніше знято',
    known_but_missing:'Відсутній у клієнті', updated_topic:'Пропущено · оновлена тема',
    unchanged:'Без змін', updated:'Тему оновлено', no_torrent_url:'Посилання не знайдено'
  };
  const query = $('findDecision').value.trim().toLowerCase();
  $('results').replaceChildren();
  for (const row of state?.decisions || []) {
    const label = labels[row.status] || row.status || '—';
    if (!(row.title+' t'+row.topic+' '+label).toLowerCase().includes(query)) continue;
    const tr = node($('results'),'tr','');
    const name = node(tr,'td','');
    topicLink(name,row);
    node(name,'small','t'+row.topic);
    node(tr,'td',row.source);
    node(tr,'td',row.size == null ? '—' : size(row.size));
    node(tr,'td',label);
    node(tr,'td',new Date(row.seen).toLocaleString('uk-UA'));
  }
  $('noResults').textContent = $('results').children.length ? '' : 'Рішень не знайдено';
}
$('findDecision').oninput = showDecisions;
let requestId = 0;
async function refresh() {
  const id = ++requestId;
  let problem = 'Немає зв’язку з API. Перевір підключення або онови сторінку.';
  try {
    const response = await fetch('/api');
    if (response.redirected || [401,403].includes(response.status)) {
      problem = 'Потрібен повторний вхід. Онови сторінку.';
      throw Error();
    }
    if (!response.ok) {
      problem = 'Помилка API · HTTP ' + response.status;
      throw Error();
    }
    problem = 'API повернув неочікувану відповідь. Перевір авторизацію.';
    const data = await response.json();
    if (id !== requestId) return;
    state = data;
    syncQueue();
    const alertBox = $('disk-alert');
    const issues = (data.rows || []).filter(t => t.warning);
    alertBox.hidden = !issues.length;
    alertBox.replaceChildren();
    if (issues.length) {
      node(alertBox, 'strong', 'Торенти з помилками · ' + issues.length);
      const list = node(alertBox, 'ul', '');
      for (const t of issues) {
        const item = node(list, 'li', '');
        node(item, 'b', t.name + ' — ');
        node(item, 'span', t.warning);
        node(item, 'code', ' ' + (t.save_path || ''));
      }
    }
    problem = 'Дані отримано, але сталася помилка відображення. Онови сторінку.';
    showDecisions();
    $('mode').textContent = state.demo ? 'ДЕМО · тестові дані' : state.dry ? 'Симуляція · DRY_RUN' : 'Робочий режим';
    $('status').textContent = state.status + (state.finished ? ' · ' + new Date(state.finished).toLocaleString('uk-UA') : '');
    $('run').disabled = state.busy;
    if (!initialized) {
      for (const [key, value] of Object.entries(state.settings)) {
        const input = $('settings').elements[key];
        if (input.type === 'checkbox') input.checked = value;
        else input.value = value;
      }
      initialized = true;
    }
    $('watches').replaceChildren();
    for (const w of state.watches) {
      const item = node($('watches'), 'div', '', 'topic bar');
      const label = node(item, 'div', '');
      topicLink(label,w);
      node(label,'small',' · t' + w.topic + ' · ' + (w.status || 'очікує перевірки'));
      action(item, 'Припинити', 'unwatch', {topic:w.topic}, 'Припинити спостереження за t' + w.topic + '?');
    }
    if (!state.watches.length) node($('watches'), 'div', 'Додайте тему Toloka для регулярної перевірки.', 'topic');
    render();
    overview();
  } catch (err) {
    if (id === requestId) $('status').textContent = problem;
    console.error(err);
  }
}
const queueForm = $('queue');
const queueFields = queueForm.elements;
let queueDirty = false, queueSaving = false;
function showLimits() {
  const enabled = queueFields.queueing_enabled.checked;
  $('queue-off').hidden = enabled;
  $('queue-limits').hidden = $('queue-limits').disabled = !enabled;
  $('queue-slow').hidden = $('queue-slow').disabled = !queueFields.dont_count_slow_torrents.checked;
  queueFields.max_active_torrents.setCustomValidity(
    enabled && queueFields.max_active_downloads.valueAsNumber > queueFields.max_active_torrents.valueAsNumber
      ? 'Загальний ліміт має бути не меншим за кількість завантажень.' : '');
}
function syncQueue() {
  const msg = $('queue-status');
  $('queue-controls').disabled = !state.queue || state.dry || queueSaving;
  if (!state.queue) {
    msg.textContent = 'Не вдалося прочитати чергу qBittorrent.';
    return;
  }
  if (!queueDirty) {
    for (const [key, value] of Object.entries(state.queue)) {
      const input = queueFields[key];
      if (input.type === 'checkbox') input.checked = value;
      else input.value = value;
    }
  }
  showLimits();
  if (state.dry) msg.textContent = 'У режимі симуляції черга доступна лише для перегляду.';
  else if (!queueDirty && !queueSaving) msg.textContent = '';
}
queueForm.oninput = () => {
  queueDirty = true;
  $('queue-status').textContent = '';
  showLimits();
};
queueForm.onsubmit = async event => {
  event.preventDefault();
  if (!state.queue || state.dry || queueSaving) return;
  const values = {};
  for (const input of queueForm.querySelectorAll('input:enabled')) {
    values[input.name] = input.type === 'checkbox' ? input.checked : input.valueAsNumber;
  }
  if (!values.queueing_enabled && state.queue.queueing_enabled &&
      !confirm('Вимкнути чергу для всього qBittorrent? Усі незупинені торенти зможуть працювати одночасно.')) return;
  queueSaving = true;
  $('queue-controls').disabled = true;
  $('queue-status').textContent = 'Застосовуємо…';
  try {
    const response = await fetch('/api/queue', {method:'POST', headers:{'Content-Type':'application/json','X-TrabBit':'1'},body:JSON.stringify(values)});
    if (!response.ok) throw Error('Не вдалося підтвердити зміни. Перевір налаштування qBittorrent.');
    queueDirty = false;
    await refresh();
    if (state.queue && !state.dry) $('queue-status').textContent = 'Застосовано до qBittorrent';
  } catch (error) {
    $('queue-status').textContent = error.message;
  } finally {
    queueSaving = false;
    $('queue-controls').disabled = !state.queue || state.dry;
  }
};
async function post(command, data = {}, headers = {}) {
  $('error').hidden = true;
  try {
    const response = await fetch('/api/' + command, {method:'POST', headers:{'Content-Type':'application/json','X-TrabBit':'1',...headers},body:JSON.stringify(data)});
    if (!response.ok) throw Error(({409:'Зачекайте завершення перевірки.',400:'Перевірте значення полів та ліміт.',403:'Дію заборонено.'})[response.status] || 'Дія не виконана. Перевірте журнал.');
    if (command === 'settings') { initialized = false; $('saved').textContent = 'Збережено'; }
    if (command === 'watch') $('watch').reset();
    await refresh();
  } catch (e) {
    $('error').textContent = e.message;
    $('error').hidden = false;
  }
}
$('run').onclick = () => post('run');
$('search').oninput = $('filter').onchange = render;
$('watch').onsubmit = event => {event.preventDefault(); post('watch', {topic:event.target.elements.topic.value});};
$('settings').oninput = () => $('saved').textContent = '';
$('settings').onsubmit = event => {
  event.preventDefault();
  if (!state) return;
  const values = {};
  for (const key of Object.keys(state.settings)) {
    const input = event.target.elements[key];
    values[key] = input.type === 'checkbox' ? input.checked : input.type === 'number' ? input.valueAsNumber : input.value.trim();
  }
  const live = state.dry && !values.dry_run;
  if (live && !confirm('Вимкнути симуляцію? З наступного циклу TrabBit зможе змінювати роздачі відповідно до вибраних правил.')) return;
  post('settings', values, live ? {'X-Confirm-Live':'yes'} : {});
};
for (const button of document.querySelectorAll('nav button')) button.onclick = () => {
  for (const tab of document.querySelectorAll('nav button')) tab.classList.toggle('active', button === tab);
  for (const section of document.querySelectorAll('section')) section.hidden = section.id !== button.dataset.tab;
  $('stats').hidden = !['overview','library'].includes(button.dataset.tab);
  $('title').textContent = button.dataset.tab === 'overview' ? 'Огляд' : button.textContent;
  document.title = 'TrabBit · ' + $('title').textContent;
  overview();
};
window.addEventListener('DOMContentLoaded',refresh);
setInterval(refresh, 15000);
