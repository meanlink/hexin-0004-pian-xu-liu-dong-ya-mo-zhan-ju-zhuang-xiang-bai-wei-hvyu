import {casts} from '../cast-api.js';
import {bind} from '../forms.js';
import {can, esc, flash, table, tag} from '../ui.js';

// 断网重试：同一次提交沿用同一个 request_id，服务端据此幂等，不重复扣名额。
function requestId() {
  return (crypto.randomUUID ? crypto.randomUUID() : String(Date.now()) + Math.random())
    .replace(/-/g, '');
}

const outcomeLabels = Object.freeze({intact: '完好', scuffed: '擦伤'});
const originLabels = Object.freeze({planned: '派检', incidental: '临时'});

function itemsTable(round) {
  return table(['顺序', '复制件', '装箱余量', '估计风险', '来源', '领检', '实查'], round.items.map(item => [
    item.risk_rank,
    item.cast_code,
    item.clearance_mm + ' mm',
    item.risk === null ? '—' : (item.risk * 100).toFixed(1) + '%',
    {html: tag(originLabels[item.origin] || item.origin)},
    {html: tag(item.counted ? '已占名额' : '未占额', item.counted ? 'usable' : '')},
    {html: item.outcome ? tag(outcomeLabels[item.outcome],
      item.outcome === 'scuffed' ? 'blocked' : 'usable') : '—'}
  ]));
}

function inspectForm(round) {
  const pending = round.planned;
  if (round.state !== 'open') return '<p class="empty">箱次已结束，只能补记已派检件的实查结论。</p>';
  if (!pending.length) return '<p class="empty">抽检名额已满，停止派检；仍可临时补记擦伤。</p>';
  return `<form class="inspect-form stage-form" data-round="${esc(round.code)}">
    <label>下一件（按风险派检）<select name="cast_code">${pending.map(code =>
      '<option value="' + esc(code) + '">' + esc(code) + '</option>').join('')}</select></label>
    <label>实查结论<select name="outcome">
      <option value="intact">完好</option><option value="scuffed">擦伤</option></select></label>
    <button type="submit">提交领检／报伤</button><p data-status hidden role="status"></p></form>`;
}

function incidentalForm(round) {
  const packed = round.candidates;
  if (round.state !== 'open' || !packed.length) return '';
  return `<form class="incidental-form stage-form" data-round="${esc(round.code)}">
    <label>临时补记（未派检件）<select name="cast_code">${packed.map(code =>
      '<option value="' + esc(code) + '">' + esc(code) + '</option>').join('')}</select></label>
    <label>实查结论<select name="outcome">
      <option value="scuffed">擦伤</option><option value="intact">完好</option></select></label>
    <button type="submit">记入本箱次</button><p data-status hidden role="status"></p></form>`;
}

function roundCard(round) {
  const head = `<header class="slip-top"><span>${esc(round.code)} · ${esc(round.site)}</span>
    ${tag(round.state === 'open' ? '开放' : '已结束', round.state === 'open' ? 'usable' : '')}</header>
    <dl class="fit-terms"><div><dt>名额</dt><dd>${esc(round.quota)}</dd></div>
    <div><dt>已占</dt><dd>${esc(round.used)}</dd></div>
    <div><dt>空额</dt><dd>${esc(round.remaining)}</dd></div>
    <div><dt>派检依据</dt><dd>${round.basis === 'risk' ? '擦伤风险' : '余量最小'}</dd></div></dl>`;
  const planned = round.planned.length
    ? '<p class="muted">这趟待拆：' + round.planned.map(esc).join('、') + '</p>'
    : '<p class="muted">没有待拆的件。</p>';
  return `<article class="seal-slip round-card" data-round="${esc(round.code)}">
    ${head}${planned}${itemsTable(round)}${inspectForm(round)}${incidentalForm(round)}
    ${can('admin') && round.state === 'open' ? '<button type="button" data-close="' +
      esc(round.code) + '">结束箱次</button>' : ''}
  </article>`;
}

function addForm(chests) {
  const options = chests.map(chest => '<option value="' + esc(chest) + '">' + esc(chest) + '</option>').join('');
  return `<form id="open-round" class="form-rail"><h3>开一次接箱抽检</h3>
    <label>箱次（讲具箱）<select name="chest" required>${options}</select></label>
    <label>去向及场次<input name="site" value="北枝流动讲座 09:00" required></label>
    <label>抽检名额<input name="quota" type="number" min="1" max="99" value="2" required></label>
    <button type="submit">开箱次并定拆检件</button><p data-status hidden role="status"></p></form>`;
}

function lateForm() {
  return `<form id="late-record" class="form-rail"><h3>迟到补记</h3>
    <p class="muted">教具已拆下或换箱重装，按件号补记仍归原箱次。</p>
    <label>复制件编号<input name="cast_code" placeholder="E-14" required></label>
    <label>实查结论<select name="outcome">
      <option value="scuffed">擦伤</option><option value="intact">完好</option></select></label>
    <button type="submit">按件补记</button><p data-status hidden role="status"></p></form>`;
}

export async function receiving(root) {
  const [, slots] = await Promise.all([casts.receiving(), casts.slots()]);
  const chests = Array.from(new Set(slots.map(row => row.chest)));
  root.innerHTML = `<div class="page-title"><h2>接箱抽检</h2>
    <p>按箱开抽检，用其它箱次的余量与结论估擦伤风险，先派风险高的件。</p></div>
    <div class="bench"><section id="round-bundle" class="round-bundle" aria-label="箱次"></section>
    ${can('operator','admin') ? '<div class="form-stack">' + addForm(chests) + lateForm() + '</div>' : ''}</div>`;
  const bundle = root.querySelector('#round-bundle');

  const render = async () => {
    const rows = await casts.receiving();
    bundle.innerHTML = rows.length ? rows.map(roundCard).join('')
      : '<p class="empty">先开一个箱次，确定名额和这趟要拆的件。</p>';
  };
  await render();

  // 同一次提交的重试沿用同一个 request_id，避免断网重试多开箱次。
  const stableId = form => {
    const id = form.dataset.requestId || requestId();
    form.dataset.requestId = id;
    return id;
  };

  bind(root, '#open-round', async (body, form) => {
    const round = await casts.openRound({...body, request_id: stableId(form)});
    delete form.dataset.requestId;
    await render();
    form.reset();
    flash(form, round.code + ' 已开箱次，待拆 ' + round.planned.length + ' 件');
  });

  bind(root, '#late-record', async (body, form) => {
    const round = await casts.recordInspection({
      cast_code: body.cast_code.trim().toUpperCase(),
      outcome: body.outcome, request_id: stableId(form)
    });
    delete form.dataset.requestId;
    await render();
    form.reset();
    flash(form, body.cast_code + ' 已归 ' + round.code + ' · ' + outcomeLabels[body.outcome]);
  });

  const submitInspection = async (form, endpoint) => {
    const button = form.querySelector('button[type=submit]');
    const body = Object.fromEntries(new FormData(form));
    // 同一次提交的重试复用同一个 request_id：断网重试不会重复扣名额。
    const id = form.dataset.requestId || requestId();
    form.dataset.requestId = id;
    button.disabled = true;
    try {
      const round = await endpoint(form.dataset.round, {
        cast_code: body.cast_code, outcome: body.outcome, request_id: id
      });
      delete form.dataset.requestId;
      await render();
      flash(root, round.code + ' · ' + body.cast_code + ' 已记 ' + outcomeLabels[body.outcome]);
    } catch (error) {
      flash(root, error.message, 'error');
      button.disabled = false;
    }
  };

  bundle.addEventListener('submit', event => {
    const form = event.target.closest('form');
    if (!form) return;
    event.preventDefault();
    // 两张表单都显式指定箱次：临时补记也落回这张箱次，不被拆装换箱带跑。
    if (form.classList.contains('inspect-form') || form.classList.contains('incidental-form')) {
      submitInspection(form, casts.inspectRound);
    }
  });

  bundle.addEventListener('click', async event => {
    const button = event.target.closest('[data-close]');
    if (!button) return;
    button.disabled = true;
    try {
      const round = await casts.closeRound(button.dataset.close);
      await render();
      flash(root, round.code + ' 已结束');
    } catch (error) {
      flash(root, error.message, 'error');
      button.disabled = false;
    }
  });
}
