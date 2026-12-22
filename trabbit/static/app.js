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
    if (!(t.name + ' t' + t.topic).toLowerCase().includes(query)) continue;
    if (filter === 'old' && !t.old || filter === 'active' && t.leeches <= 0 || filter === 'loading' && t.progress >= 1) continue;
    const tr = node($('list'), 'tr', '', t.old ? 'old' : '');
    const cell = text => node(tr, 'td', text);
    const name = cell('');
    topicLink(name,t);
    name.title = t.hash;
    node(name, 'small', (t.topic ? 't' + t.topic : '') + (t.old ? ' · Замінено · ' + t.note : ''));
    node(cell(t.state), 'small', (100*t.progress).toFixed(1) + '%');
    cell(size(t.size));
    node(cell(t.ratio.toFixed(2)), 'small', '↑ ' + size(t.uploaded));
    cell(t.seeds + ' / ' + t.leeches);
    node(cell('↓ ' + size(t.down) + '/с'), 'small', '↑ ' + size(t.up) + '/с');
    const controls = cell('');
    const stopped = /^(paused|stopped)/.test(t.state);
    action(controls, stopped ? 'Запустити' : 'Пауза', stopped ? 'start' : 'stop', {hash:t.hash});
    action(controls, 'Зняти', 'remove', {hash:t.hash}, 'Зняти «' + t.name + '» з qBittorrent? Файли залишаться на диску.');
  }
  if (!$('list').children.length) $('empty').textContent = 'Роздач не знайдено';
}
async function refresh() {
  try {
    const response = await fetch('/api');
    if (!response.ok) throw Error();
    state = await response.json();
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
  } catch { $('status').textContent = 'Не вдалося отримати дані TrabBit'; }
}
async function post(command, data = {}) {
  $('error').hidden = true;
  try {
    const response = await fetch('/api/' + command, {method:'POST', headers:{'Content-Type':'application/json','X-TrabBit':'1'},body:JSON.stringify(data)});
    if (!response.ok) throw Error(({409:'Зачекайте завершення перевірки.',400:'Перевірте значення полів та ліміт.',403:'Дію заборонено.'})[response.status] || 'Дія не виконана. Перевірте журнал.');
    if (command === 'settings') $('saved').textContent = 'Збережено';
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
    values[key] = input.type === 'checkbox' ? input.checked : input.valueAsNumber;
  }
  post('settings', values);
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
