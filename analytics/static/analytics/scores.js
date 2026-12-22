'use strict';
const byId = id => document.getElementById(id);
const expiry = byId('expiry'), size = byId('window-size'), slider = byId('slider');
const terms = byId('terms'), smooth = byId('smooth'), period = byId('period'), pair = byId('pair');
const cards = document.querySelectorAll('.summary b'), statusText = byId('status');
const names = ['CR', 'Si', 'Eu'];
const settingsKey = 'spread-scores-settings';
let saved;
try {saved = JSON.parse(localStorage.getItem(settingsKey));} catch {}
saved ??= {};

for (const [input, value] of [[size, saved.window], [period, saved.period]]) {
  if (Number.isInteger(value) && value >= Number(input.min) && value <= Number(input.max)) input.value = value;
}
slider.value = size.value;
for (const [select, value] of [[terms, saved.terms], [pair, saved.pair]]) {
  if (Array.from(select.options).some(option => option.value === value)) select.value = value;
}
if (typeof saved.ema === 'boolean') smooth.checked = saved.ema;
period.disabled = !smooth.checked;
let selected = typeof saved.series === 'string' && /^[HMUZ]\d{4}$/.test(saved.series) ? saved.series : '';
let activeWindow = Number(size.value), activePeriod = Number(period.value);

function saveSettings() {
  const settings = {series: selected, window: activeWindow, terms: terms.value,
    ema: smooth.checked, period: activePeriod, pair: pair.value};
  try {localStorage.setItem(settingsKey, JSON.stringify(settings));} catch {}
}

const chart = LightweightCharts.createChart(byId('chart'), {
  autoSize: true, timeScale: {timeVisible: true, secondsVisible: false, minBarSpacing: 0.02},
  crosshair: {mode: LightweightCharts.CrosshairMode.Normal},
  localization: {locale: 'ru-RU'}
});
const lines = [...names, pair.value].map((title, index) => {
  const line = chart.addSeries(LightweightCharts.LineSeries, {
    title, lineWidth: 2, priceLineVisible: false,
    priceFormat: {type: 'price', precision: 3, minMove: 0.001},
    autoscaleInfoProvider: () => ({priceRange: {minValue: -1, maxValue: 1}})
  }, index);
  line.createPriceLine({price: 0, color: '#808489', lineWidth: 1, lineStyle: 2, axisLabelVisible: false});
  return line;
});
const labels = chart.panes().map(pane => {
  pane.setStretchFactor(1);
  return LightweightCharts.createTextWatermark(pane, {horzAlign: 'left', vertAlign: 'top', lines: []});
});
function labelPanes() {
  const color = getComputedStyle(document.documentElement).getPropertyValue('--ink').trim();
  labels.forEach((label,i) => label.applyOptions({lines: [{
    text: names[i] || pair.value, color, fontSize: 13, fontStyle: 'bold'
  }]}));
}
function applyTheme() {
  const css = getComputedStyle(document.documentElement);
  const color = key => css.getPropertyValue('--' + key).trim();
  const separator = color('pane-separator');
  chart.applyOptions({
    layout: {background: {color: color('panel')}, textColor: color('ink'),
      panes: {separatorColor: separator, separatorHoverColor: separator}},
    grid: {vertLines: {color: color('grid')}, horzLines: {color: color('grid')}}
  });
  lines.forEach((line,i) => line.applyOptions({color: color(i === 3 ? 'accent' : 'curve')}));
  labelPanes();
}
applyTheme();
byId('theme').onclick = () => {
  const root = document.documentElement;
  root.dataset.theme = root.dataset.theme === 'light' ? 'dark' : 'light';
  try {localStorage.setItem('spread-theme', root.dataset.theme);} catch {}
  applyTheme();
};

let points = [], displayed = '', revision = 0, request;
function draw() {
  const [a,b] = [[0,1],[1,2],[0,2]][pair.selectedIndex];
  const data = lines.map(() => []);
  const alpha = 2 / (activePeriod + 1);
  let previous;
  for (const [time, ...raw] of points) {
    const values = smooth.checked && previous
      ? raw.map((value,i) => previous[i] + alpha * (value - previous[i]))
      : raw;
    values.forEach((value,i) => data[i].push({time,value}));
    data[3].push({time,value:(values[a] - values[b]) / 2});
    previous = values;
  }
  lines[3].applyOptions({title: pair.value});
  lines.forEach((line,i) => line.setData(data[i]));
  cards.forEach((card,i) => {card.textContent = previous ? previous[i].toFixed(3) : '—';});
}

async function load(reset = false) {
  const current = ++revision;
  if (request) request.abort();
  request = new AbortController();
  if (reset) {
    points = []; draw(); statusText.textContent = 'Расчёт…';
  }
  try {
    const query = new URLSearchParams({series:selected, window:activeWindow, terms:terms.value});
    const response = await fetch('/api/scores/?'+query, {cache:'no-store', signal:request.signal});
    if (current !== revision) return;
    if (response.status === 400 && selected) {
      selected = ''; saveSettings();
      return load(reset);
    }
    if (!response.ok) throw Error();
    const data = await response.json();
    if (current !== revision) return;
    expiry.replaceChildren(...data.options.map(code=>new Option(code,code)));
    expiry.value = data.series; expiry.disabled = !data.options.length;
    const fit = displayed !== data.series || !points.length;
    points = data.points; displayed = data.series; draw();
    if (points.length && fit) chart.timeScale().fitContent();
    const last = points.at(-1);
    statusText.textContent = last ? points.length+' оценок · '+new Date(last[0]*1000).toISOString().slice(0,16).replace('T',' ')+' UTC'
      : data.series ? 'Общих баров: '+data.bars+' из '+(data.window+1)+' для первой оценки.' : 'Нет общей серии CR, Si и Eu.';
  } catch {
    if (current === revision) statusText.textContent = 'Не удалось загрузить оценки. Повтор через минуту.';
  }
}
function changeWindow() {
  if (!size.reportValidity()) {size.value = activeWindow; return;}
  activeWindow = Number(size.value); slider.value = activeWindow; saveSettings(); load(true);
}
slider.oninput = () => {size.value = slider.value;};
slider.onchange = changeWindow;
size.onchange = changeWindow;
expiry.onchange = () => {selected = expiry.value; saveSettings(); load(true);};
terms.onchange = () => {saveSettings(); load(true);};
pair.onchange = () => {saveSettings(); labelPanes(); draw();};
smooth.onchange = () => {period.disabled = !smooth.checked; saveSettings(); draw();};
period.onchange = () => {
  if (!period.reportValidity()) {period.value = activePeriod; return;}
  activePeriod = Number(period.value); saveSettings(); draw();
};
byId('fit').onclick = () => chart.timeScale().fitContent();
load(); setInterval(load,60000);
