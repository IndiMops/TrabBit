let hours = 6;
function topicLink(parent, t) {
  const label = t.name || t.title;
  if (!/^[0-9]+$/.test(t.topic) || !/^https?:\/\//i.test(state.toloka)) {
    return node(parent, 'span', label);
  }
  const link = node(parent, 'a', label);
  link.href = state.toloka + '/t' + t.topic;
  link.target = '_blank';
  link.rel = 'noopener noreferrer';
  link.title = 'Відкрити тему t' + t.topic + ' на Toloka у новій вкладці';
  return link;
}

const clock = minute => new Date(minute * 60000).toLocaleTimeString('uk-UA', {hour:'2-digit',minute:'2-digit'});
function plot(id, data, fields, colors, format, end) {
  const container = $(id);
  container.replaceChildren();
  if (!data.length) {
    node(container, 'p', 'Поки немає вимірювань за цей час.');
    return;
  }
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  container.append(svg);
  const width = Math.max(270, container.clientWidth);
  const left = width < 400 ? 73 : 90;
  const span = width - left - 19;
  const start = end - hours*60 + 1;
  const max = Math.max(1, ...data.flatMap(row => fields.map(i => row[i])));
  const scale = Math.ceil(max/4)*4;
  const x = minute => left + span*(minute-start)/(end-start);
  const y = value => 160 - value/scale*142;
  const draw = (tag, attrs, text) => {
    const el = document.createElementNS(svg.namespaceURI, tag);
    for (const [key,value] of Object.entries(attrs)) el.setAttribute(key,value);
    if (text !== undefined) el.textContent = text;
    svg.append(el);
    return el;
  };
  svg.setAttribute('viewBox', '0 0 ' + width + ' 194');
  svg.setAttribute('role','img');
  svg.setAttribute('aria-label', 'Пік за ' + hours + ' год — ' + format(max === 1 && !data.some(r=>fields.some(i=>r[i])) ? 0 : max));
  for (let i=0; i<=4; i++) {
    const v = scale*i/4;
    draw('line', {x1:left,x2:width-19,y1:y(v),y2:y(v),stroke:'#e3edef'});
    draw('text', {x:left-8,y:y(v)+4,'text-anchor':'end'},format(v));
  }
  const ticks = width < 410 ? 3 : 5;
  for (let i=0; i<=ticks; i++) {
    const m = Math.round(start+(end-start)*i/ticks);
    draw('text',{x:x(m),y:183,'text-anchor':'middle'},clock(m));
  }
  fields.forEach((field,i) => {
    const segments = [];
    for (const r of data) {
      if (!segments.length || r[0] - segments.at(-1).at(-1)[0] > 1) segments.push([]);
      segments.at(-1).push(r);
    }
    for (const group of segments) {
      const points = group.map(r=>x(r[0])+','+y(r[field])).join(' ');
      if (group.length > 1) {
        draw('polygon',{points:x(group[0][0])+',160 '+points+' '+x(group.at(-1)[0])+',160',fill:colors[i],opacity:.09});
        draw('polyline',{points,stroke:colors[i],fill:'none','stroke-width':2,'stroke-linejoin':'round'});
      }
      if (group.length === 1 || group.at(-1) === data.at(-1))
        draw('circle',{cx:x(group.at(-1)[0]),cy:y(group.at(-1)[field]),r:3,fill:colors[i]});
    }
  });
  const cursor = draw('line',{y1:14,y2:160,stroke:'#617782','stroke-dasharray':'3 3',visibility:'hidden'});
  const tip = node(container,'small','','tip');
  function explain(row) {
    tip.textContent = clock(row[0]) + '  ·  ' + (fields.length === 1 ? 'Підключення — ' + row[3] : '↑ ' + format(row[1]) + '   ↓ ' + format(row[2]));
  }
  explain(data.at(-1));
  svg.onpointermove = event => {
    const pos = (event.clientX-svg.getBoundingClientRect().left)*width/svg.clientWidth;
    const row = data.reduce((a,b)=>Math.abs(x(a[0])-pos)<Math.abs(x(b[0])-pos)?a:b);
    cursor.setAttribute('x1',x(row[0]));
    cursor.setAttribute('x2',x(row[0]));
    cursor.setAttribute('visibility','visible');
    explain(row);
  };
  svg.onpointerleave = () => {cursor.setAttribute('visibility','hidden'); explain(data.at(-1));};
}

function overview() {
  if (!state || $('overview').hidden) return;
  const end = Math.floor(Date.now()/60000);
  const data = state.traffic.filter(r => r[0] > end-hours*60 && r[0] <= end);
  plot('speed', data, [2,1], ['#5373d9','#008676'], v=>size(v)+'/с', end);
  plot('audience', data, [3], ['#8860c7'], String, end);
  $('peak').textContent = data.length ? 'Пік · ' + Math.max(...data.map(r=>r[3])) : '';
  const metric = $('rank').value;
  const torrents = [...(state.rows || [])].sort((a,b)=>b[metric]-a[metric]);
  $('leaders').replaceChildren();
  if (!torrents.length) node($('leaders'),'p',state.rows ? 'Немає роздач' : 'qBittorrent недоступний');
  for (const t of torrents.slice(0,5)) {
    const box = node($('leaders'),'div','','leader');
    const line = node(box,'div','','rankline');
    topicLink(line,t);
    const val = t[metric];
    node(line,'b',metric === 'ratio' ? val.toFixed(2) : metric === 'leeches' ? val : size(val)+(metric === 'up'?'/с':''));
    const bar = node(box,'progress','');
    bar.max = Math.max(.001,torrents[0][metric]);
    bar.value = Math.max(0,val);
    bar.setAttribute('aria-label',t.name);
  }
  $('peers').replaceChildren();
  $('peerInfo').textContent = '';
  const sample = state.peers;
  if (!sample || !state.rows || Date.now()/1000 - sample.timestamp > 150) {
    node($('peers'),'p','Немає свіжих даних про підключення.');
    return;
  }
  const order = $('order').value;
  const byHash = new Map(torrents.map(t=>[t.hash,t]));
  const peers = sample.rows.filter(p=>byHash.has(p.hash) && p[order]>0).sort((a,b)=>b[order]-a[order]);
  for (const p of peers.slice(0,5)) {
    const row = node($('peers'),'div','','peer');
    const who = node(row,'div','');
    node(who,'b','#' + p.alias.toUpperCase() + ' · ' + (p.progress*100).toFixed(1) + '%');
    topicLink(who,byHash.get(p.hash));
    const amount = node(row,'div','');
    node(amount,'b',size(p.up)+'/с');
    node(amount,'small',size(p.uploaded));
  }
  if (!peers.length) node($('peers'),'p',sample.failed ? 'Дані доступні лише частково.' : 'Немає передач за цим показником.');
  $('peerInfo').textContent = clock(sample.timestamp/60) + ' · З віддачею — ' + sample.active + (sample.failed ? ' · Недоступно роздач — '+sample.failed : '') + ' · Швидкість і обсяг за підключення';
}
$('rank').onchange = $('order').onchange = overview;
for (const btn of document.querySelectorAll('#ranges button')) btn.onclick = () => {
  hours = Number(btn.dataset.hours);
  for (const other of document.querySelectorAll('#ranges button')) other.classList.toggle('chosen',btn===other);
  overview();
};
window.addEventListener('resize',overview);
